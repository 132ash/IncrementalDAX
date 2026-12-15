"""Build and verify the pinned, unpatched AgentENV used by A and A-drop."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import tomllib

from IDAX_sandbox.scripts import build_manifest as bm
from IDAX_sandbox.scripts.prepare import (ROOT, LOCK, acquire, prepare_source, validate_source,
                                           verify_input, file_sha256)

OUTPUT = ROOT / "build/fair/upstream"
SOURCE = OUTPUT.parent / "agentenv"
MANIFEST = OUTPUT / "build-manifest.json"
CARGO = ["cargo", "build", "-j", "32", "--release", "--locked", "-p", "agentenv", "--bin", "server",
         "-p", "aenv", "--bin", "aenv", "-p", "uvm-ublk-daemon", "--bin", "uvm-ublk-daemon"]


def acquire_tools(regctl, spec):
    """Check the linux/amd64 OCI manifest and its only layer before unpacking."""
    cache = Path(os.environ.get("IDAX_INPUTS", ROOT / "build/inputs"))
    repo, digest = spec["image"].split("@sha256:")

    def fetch(name, expected, *args):
        dest = cache / name
        if not dest.exists() and "IDAX_INPUTS" not in os.environ:
            with tempfile.TemporaryDirectory(dir=cache) as tmp:
                path = Path(tmp) / name
                with path.open("xb") as stream:
                    subprocess.run([regctl, *args], stdout=stream, check=True)
                verify_input(path, expected)
                path.replace(dest)
        verify_input(dest, expected)
        return dest

    manifest = fetch(f"tools-{spec['version']}.json", {"sha256": digest},
                     "manifest", "get", spec["image"], "--format", "raw-body")
    layer, = json.loads(manifest.read_text())["layers"]
    if layer["digest"] != "sha256:" + spec["sha256"] or layer["size"] != spec["size"]:
        raise ValueError("wrong tools layer")
    return fetch(spec["file"], spec, "blob", "get", repo, layer["digest"])


def tools_ext4(archive, drive):
    """Use AgentENV's supported ext4 backend so all data have a single local inode."""
    with tempfile.TemporaryDirectory(dir=drive.parent) as tmp, tarfile.open(archive) as tools:
        root = Path(tmp) / "root"
        # The pinned layer contains /etc/mtab -> /proc/self/mounts.
        subprocess.run(["tar", "-xzpf", archive, "-C", tmp], check=True)
        members = tools.getmembers()
        stamp = str(members[0].mtime)
        env = dict(os.environ, E2FSPROGS_FAKE_TIME=stamp)
        uuid = "70334dcb-f6cd-db6f-586c-db4a7bb2b675"
        # Place the image outside its input directory.
        subprocess.run(["mkfs.ext4", "-q", "-d", tmp, "-b", "4096", "-m0", "-O", "^has_journal",
                        "-U", uuid, "-E", f"hash_seed={uuid},lazy_itable_init=0,nodiscard",
                        drive, "20M"], check=True, env=env)
        edits = []
        for item in members:
            for field, value in dict(uid=item.uid, gid=item.gid, atime="@"+stamp, ctime="@"+stamp).items():
                edits.append(f"sif /{item.name} {field} {value}\n")
        subprocess.run(["debugfs", "-w", "-f", "-", drive], input="".join(edits), text=True,
                       check=True, env=env, stdout=subprocess.DEVNULL)
        # Compare every original directory, mode, executable, text file and symlink.
        root.mkdir()
        subprocess.run(["debugfs", "-R", "rdump / .", drive], cwd=root, check=True, stderr=subprocess.DEVNULL)
        contents = {}
        for item in members:
            p = root / item.name
            if p.lstat().st_mode & 0o7777 != item.mode:
                raise ValueError("wrong tools mode: " + item.name)
            if item.isfile():
                value = sha256(tools.extractfile(item).read()).hexdigest()
                if file_sha256(p) != value:
                    raise ValueError("wrong tools bytes: " + item.name)
            elif item.issym() and str(p.readlink()) == item.linkname:
                value = item.linkname
            elif item.isdir() and p.is_dir():
                value = "directory"
            else:
                raise ValueError("wrong tools entry: " + item.name)
            contents[item.name] = value
        return contents


def provision():
    manifest = bm.provenance("upstream", fair=True)
    source, assets = manifest["sources"]["agentenv"], manifest["assets"]
    prepare_source("agentenv", SOURCE, source=source)
    deps = tomllib.loads((SOURCE / "config/deps_manifest.toml").read_text())
    for key, spec in assets.items():
        if deps[key].get("kvm", deps[key])["version"] != spec["version"]:
            raise ValueError(f"{key} differs from config/deps_manifest.toml")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    regctl = OUTPUT / bm.artifact_paths("upstream")["regctl"]
    regctl.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(acquire(assets["regclient"]), regctl)
    regctl.chmod(0o755)
    overlay = OUTPUT / "assets/overlaybd"
    with tarfile.open(acquire(assets["overlaybd"])) as package:
        package.extractall(overlay, filter="data")
    (overlay / "tools-release.json").write_text(json.dumps({
        "tag_name": assets["overlaybd"]["version"],
        "asset_name": Path(assets["overlaybd"]["url"]).name, "digest": None}))
    with tarfile.open(acquire(assets["firecracker"])) as package:
        package.extractall(OUTPUT / "firecracker-target", filter="data")
    (OUTPUT / "kernel").mkdir(exist_ok=True)
    shutil.copyfile(acquire(assets["kernel"]), OUTPUT / "kernel/vmlinux")
    tools = OUTPUT / "tools.ext4"
    manifest["tools_contents"] = tools_ext4(acquire_tools(regctl, assets["tools"]), tools)
    bm.check_tools(tools, "upstream", manifest["envd_version"], fair=True)
    rustc = subprocess.check_output(["rustc", "-V"], text=True).strip()
    if rustc.split()[1] != LOCK["rust"]:
        raise ValueError("source IDAX_sandbox/scripts/env.sh before building")
    subprocess.run(CARGO, check=True, cwd=SOURCE, env=dict(os.environ, CARGO_TARGET_DIR=str(OUTPUT / "cargo")))
    validate_source(SOURCE, source, clean=True)
    locks = [str((SOURCE / name).relative_to(ROOT)) for name in
             ("Cargo.lock", "config/default.toml", "config/deps_manifest.toml")]
    manifest.update(artifacts=bm.artifacts(OUTPUT, "upstream"), rust_toolchain=LOCK["rust"], rustc=rustc,
                    cargo_command=CARGO, cargo_flags=["--release", "--locked"],
                    cargo_target_dir=str(OUTPUT / "cargo"), source_dir=str(SOURCE),
                    dependency_locks=locks, inputs=bm.build_inputs(OUTPUT, "upstream", locks))
    manifest["elf_ids"] = bm.elf_ids(OUTPUT, manifest["artifacts"])
    manifest["build_id"] = bm.build_identity(manifest)
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=2) + "\n")
    tmp.replace(MANIFEST)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not args.check and not MANIFEST.exists():
        provision()
    manifest = bm.load_manifest(MANIFEST, "upstream", verify=True)
    validate_source(SOURCE, manifest["sources"]["agentenv"], clean=True)
    if bm.build_inputs(OUTPUT, "upstream", manifest["dependency_locks"]) != manifest["inputs"]:
        raise ValueError("changed build inputs")
    print(MANIFEST, manifest["build_id"])


if __name__ == "__main__":
    main()
