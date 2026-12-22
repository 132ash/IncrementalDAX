"""Build a private, switchable native storage and virtio-blk experiment."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .next_build import BUILD as BASE, ROOT, manifest
from IDAX_sandbox.scripts.prepare import LOCK, validate_source

BUILD = ROOT / "build/version-reclamation"
PARENT = BASE / "integrated"
TOOL = "tools.ext4"


def parent():
    from evaluation.checkpoint.suite import build_sources, MEASURED_BUILD
    info = manifest.load_manifest(PARENT / "build-manifest.json", "integrated", verify=True)
    if info["build_id"] != MEASURED_BUILD:
        raise ValueError("unexpected kernel, tools or service")
    build_sources(info)
    return info


def sources():
    validate_source(ROOT / "vendor/agentenv", dict(LOCK["agentenv"], patch=LOCK["storage_patch"]))
    paths = [Path(__file__).resolve(), ROOT / "Cargo.toml", ROOT / "Cargo.lock",
             ROOT / "scripts/apply-storage.py", ROOT / "scripts/native_runtime.py",
             ROOT / "scripts/ram_pack.py", ROOT.parent / LOCK["storage_patch"],
             ROOT / "vendor/agentenv/Cargo.lock", ROOT / "scripts/build-tools.sh",
             *(ROOT / "src/storage").glob("*.rs"),
             *(ROOT.parent / "idaxfs/src/bin/support").glob("native*.rs"),
             *(ROOT / "build/integrated/storage-integration-base").rglob("*.rs"),
             *(ROOT / "vendor/agentenv/storage").rglob("*.rs"),
             *(ROOT / "vendor/agentenv/storage").rglob("Cargo.toml")]
    return {str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in paths}


def native():
    before = sources()
    with TemporaryDirectory(dir=BUILD) as tmp:
        work = Path(tmp) / ROOT.name
        (Path(tmp) / "idaxfs").symlink_to(ROOT.parent / "idaxfs")
        (work / "build/integrated/patches").mkdir(parents=True)
        for name in ("Cargo.toml", "Cargo.lock"):
            shutil.copy2(ROOT / name, work / name)
        for name in ("scripts", "src/storage", "src/agentenv", "vendor/agentenv",
                     "build/integrated/storage-integration-base", "build/integrated/storage-integration-last"):
            shutil.copytree(ROOT / name, work / name, symlinks=True,
                            ignore=shutil.ignore_patterns(".git", "target", "__pycache__"))
        subprocess.run(["/usr/bin/python3", "-B", work / "scripts/apply-storage.py"], check=True)
        for cmd in ("test", "build"):
            subprocess.run(["cargo", cmd, "--offline", "--locked", "--release", "--bin", "idax-native"],
                           cwd=work, check=True, env=dict(os.environ, CARGO_TARGET_DIR=str(BUILD / "cargo"),
                                                         CARGO_BUILD_JOBS="20"))
    if sources() != before:
        raise ValueError("storage inputs changed during build")
    (BUILD / "native-inputs.json").write_text(json.dumps(before, sort_keys=True))


def probes():
    # Reuse the prepared kernel's symbol versions without modifying its tree.
    parent()
    dest = BUILD / "probes"
    dest.mkdir(exist_ok=True)
    for name in ("probe.c", "ownership.h", "writeback.h"):
        shutil.copy2(Path(__file__).parents[1] / "checkpoint/probes" / name, dest)
    shutil.copy2(dest / "probe.c", dest / "large.c")
    (dest / "Makefile").write_text(
        "obj-m := lifecycle.o ownership.o\nlifecycle-y := large.o\nownership-y := probe.o\n"
        "CFLAGS_large.o += -DIDAX_OWNERSHIP -DIDAX_LARGE_RING\nCFLAGS_probe.o += -DIDAX_OWNERSHIP\n")
    subprocess.run(["make", "-s", "-j4", "-C", BASE / "vendor/linux", f"O={BASE / 'kernel'}",
                    f"M={dest}", "modules"], check=True)


def tools(drive):
    # Preserve the service, helper and tools disk UUID. Change only PID 1's mount selection.
    def read():
        return subprocess.check_output(["debugfs", "-R", "cat /init", drive], text=True)
    script = read()
    old = "$BB mount -n -o rw /dev/vdb /mnt/user"
    if script.count(old) != 1:
        raise ValueError("unrecognized user disk bootstrap")
    script = script.replace(old, """opts=rw
if [ "$($BB cat /sys/block/vdb/queue/discard_max_bytes)" -gt 0 ]; then
    opts=rw,discard
fi
$BB mount -n -o "$opts" /dev/vdb /mnt/user""")
    with TemporaryDirectory(dir=BUILD) as tmp:
        init = Path(tmp) / "init"
        init.write_text(script)
        init.chmod(0o755)
        subprocess.run(["debugfs", "-w", "-f", "-", drive], check=True, text=True,
                       input=f'rm /init\nwrite "{init}" /init\n')
    if read() != script:
        raise ValueError("tools bootstrap did not persist")
    subprocess.run(["e2fsck", "-fn", drive], check=True)


def install():
    from . import discard_vmm
    info = parent()
    inputs = {}
    for key, current in (("native", sources()), ("vmm", discard_vmm.inputs())):
        if current != json.loads((BUILD / (key + "-inputs.json")).read_bytes()):
            raise ValueError("stale build " + key)
        inputs.update(current)
    if (BUILD / "integrated").exists():
        raise FileExistsError("existing experiment installation")
    with TemporaryDirectory(dir=BUILD) as tmp:
        stage = Path(tmp) / "integrated"
        shutil.copytree(PARENT, stage, symlinks=True)
        for name in ("firecracker", "idax-native"):
            rel = info["artifacts"][name]["path"]
            shutil.copy2(BUILD / rel, stage / rel)
        tools(stage / TOOL)
        manifest.check_tools(stage / TOOL, "integrated", info["envd_version"])
        records = manifest.artifacts(stage, "integrated")
        info.update(parent_build_id=info["build_id"], artifacts=records,
                    elf_ids=manifest.elf_ids(stage, records), optimization_inputs=inputs)
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        stage.rename(BUILD / "integrated")
    print(manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)["build_id"])


if __name__ == "__main__":
    steps = {f.__name__: f for f in (native, probes, install)}
    parser = argparse.ArgumentParser()
    parser.add_argument("steps", nargs="+", choices=steps)
    BUILD.mkdir(exist_ok=True)
    for step in parser.parse_args().steps:
        steps[step]()
