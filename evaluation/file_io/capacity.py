"""Build a private, single-layer OCI fixture at a requested ext4 capacity."""

import asyncio
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from hashlib import file_digest, sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from evaluation.setup.next_build import BUILD
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.host import ready

ASSETS = BUILD / "integrated/assets"
TYPE = "application/vnd.oci.image."


def digest(blob):
    return "sha256:" + sha256(blob).hexdigest()


def file_id(path):
    with path.open("rb") as f:
        return "sha256:" + file_digest(f, "sha256").hexdigest()


def pack(tmp, binary, gib, size):
    fs = tmp / "fs"
    for sub in ("etc", "tmp", "bin", "usr/bin", "testbed", "dev", "sys", "proc", "run", "root", "opt"):
        (fs / sub).mkdir(parents=True)
    (fs / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")
    (fs / "etc/group").write_text("root:x:0:\n")
    (fs / "etc/capacity").write_text(str(gib))
    (fs / "tmp").chmod(0o1777)
    shutil.copy("/usr/bin/busybox", fs / "bin")
    for command in [
        "sh",
        "mkdir",
        "cat",
        "uname",
        "chmod",
        "cp",
        "mv",
        "ls",
        "rm",
        "stat",
        "mount",
        "umount",
        "tar",
        "grep",
        "sed",
        "ln",
        "sleep",
    ]:
        (fs / "bin" / command).symlink_to("busybox")
    shutil.copy("/usr/bin/bash", fs / "bin")
    shutil.copy("/usr/bin/python3.12", fs / "usr/bin")
    (fs / "usr/bin/python3").symlink_to("python3.12")
    stdlib = fs / "usr/lib/python3.12"
    shutil.copytree("/usr/lib/python3.12", stdlib, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for path in (fs / "bin/bash", fs / "usr/bin/python3.12", *stdlib.glob("lib-dynload/*.so")):
        output = subprocess.check_output(["ldd", path], text=True)
        for name in re.findall(r"(/[^\s]+) \(", output):
            dest = fs / name[1:]
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                shutil.copy(name, dest)
    subprocess.run([binary, "make", fs / "testbed/.file-io-data", str(size)], check=True)
    layer = tmp / "layer.tar"
    subprocess.run(
        ["tar", "--sort=name", "--mtime=@0", "--owner=0", "--group=0", "-cf", layer, "-C", fs, "."],
        check=True,
    )
    return layer


def convert(tmp, layer, gib):
    tools = ASSETS / "overlaybd/bin"
    global_file = tmp / "config.json"
    global_file.write_bytes(
        canonical(
            dict(
                logConfig=dict(logPath=str(tmp / "conversion.log"), logLevel=1),
                cacheConfig=dict(cacheDir=str(tmp / "cache"), cacheType="file", cacheSizeGB=1),
                ioEngine=2,
                download=dict(enable=False),
                p2pConfig=dict(enable=False),
                enableAudit=False,
            )
        )
    )
    image = tmp / "image.json"
    image.write_bytes(
        canonical(
            dict(
                lowers=[],
                upper=dict(data=str(tmp / "upper.data"), index=str(tmp / "upper.index")),
                resultFile=str(tmp / "result"),
            )
        )
    )
    for step, args in (
        ("create", ["upper.data", "upper.index", str(gib)]),
        ("apply", ["--mkfs", "--service_config_path=" + str(global_file), layer, image]),
        ("commit", ["upper.data", "upper.index", "overlaybd.commit"]),
    ):
        subprocess.run([tools / ("overlaybd-" + step), *args], cwd=tmp, check=True)
    return tmp / "overlaybd.commit"


@contextmanager
def manifest_service(manifest, config):
    # Only the local AgentENV resolver reads these two content-addressed objects.
    documents = {
        "/v2/": ("application/json", b"{}"),
        "/v2/fixture/manifests/" + digest(manifest): (TYPE + "manifest.v1+json", manifest),
        "/v2/fixture/blobs/" + digest(config): (TYPE + "config.v1+json", config),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in documents:
                self.send_error(404)
                return
            mime, blob = documents[self.path]
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Docker-Content-Digest", digest(blob))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(blob)

        do_HEAD = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield "localhost:" + str(server.server_port)
        finally:
            server.shutdown()
            worker.join()


async def exercise(root, label, gib, callback, size=128):
    """Provision the real local commit, then use the ordinary sealed-cache runner."""
    folder = root / ("capacity-" + label)
    folder.mkdir(mode=0o750)
    os.chown(folder, -1, root.stat().st_gid)
    binary = root / "fixture"
    with TemporaryDirectory(dir=folder) as work:
        tmp = Path(work)
        tmp.chmod(0o750)
        layer = pack(tmp, binary, gib, size)
        commit = convert(tmp, layer, gib)
        layer_id, commit_id = file_id(layer), file_id(commit)
        config = canonical(
            dict(
                architecture="amd64",
                os="linux",
                config=dict(Env=["PATH=/bin:/usr/bin"], WorkingDir="/testbed", Cmd=["/bin/bash"]),
                rootfs=dict(type="layers", diff_ids=[layer_id]),
            )
        )
        manifest = canonical(
            dict(
                schemaVersion=2,
                mediaType=TYPE + "manifest.v1+json",
                config=dict(mediaType=TYPE + "config.v1+json", digest=digest(config), size=len(config)),
                layers=[dict(mediaType=TYPE + "layer.v1.tar", size=layer.stat().st_size, digest=layer_id)],
            )
        )
        (folder / "manifest.json").write_bytes(manifest)
        (folder / "config.json").write_bytes(config)
        (folder / "conversion.json").write_bytes(
            canonical(
                dict(
                    gib=gib,
                    commit=commit_id,
                    layer=layer_id,
                    generator=file_id(Path(__file__)),
                    binary=file_id(binary),
                )
            )
        )

        def install(directory):
            image = directory / "service/image-cache"
            body = image / "commits" / commit_id.replace(":", "-") / "overlaybd.commit"
            body.parent.mkdir(parents=True)
            os.link(commit, body)
            check(file_id(body) == commit_id, "converted image changed")
            cfg = image / "configs" / (digest(manifest).replace(":", "-") + "-image.json")
            cfg.parent.mkdir()
            cfg.write_bytes(
                canonical(
                    dict(
                        repoBlobUrl="",
                        resultFile="",
                        upper={},
                        lowers=[dict(file=str(body), digest=commit_id, size=body.stat().st_size)],
                    )
                )
            )

        with manifest_service(manifest, config) as host:
            target = json.loads((root / "target.json").read_bytes())
            reg = folder / "regctl.json"
            await asyncio.to_thread(
                subprocess.run,
                [next((ASSETS / "regctl").glob("*/regctl")), "registry", "set", host, "--tls", "disabled"],
                env=dict(REGCTL_CONFIG=str(reg)),
                check=True,
            )
            target["regctl_config"] = str(reg)
            plan = folder / "target.json"
            plan.write_bytes(canonical(target))
            image = dict(
                reference=f"{host}/fixture@{digest(manifest)}",
                digest_type="manifest",
                digest=digest(manifest),
            )
            task = dict(
                spec=dict(task_id="cap" + str(gib), image=image, vcpu=2, memory_mib=8192),
                env=dict(PATH="/bin:/usr/bin"),
                cwd="/testbed",
                bootstrap=[],
            )
            task["input_digest"] = identity(task)
            await ready(plan, "capacity", "C", build=True, synthetic=task, prepare_local=install)
            selection = await ready(plan, "capacity", "C", synthetic=task)
            await callback(selection)
