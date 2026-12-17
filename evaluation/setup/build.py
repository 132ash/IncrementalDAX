"""Isolated opt19 guest build on the verified opt18 service, VMM and tools."""
import argparse
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from IDAX_sandbox.scripts import build_manifest as manifest
from IDAX_sandbox.scripts.prepare import ROOT

HERE = Path(__file__).resolve().parent
BASE = ROOT / "build/opt18/integrated"
BUILD = ROOT / "build/opt19"
DRIVER = ROOT.parent / "idaxfs/linux/idax"
PATCH = DRIVER.parent / "patches/linux-handoff.patch"
TREE = BUILD / "vendor/linux"
OUT = BUILD / "kernel"


def inputs():
    files = [Path(__file__).resolve(), PATCH, ROOT / "scripts/apply-guest.py",
             ROOT / "src/guest-platform.inc", ROOT / "src/guest/native_drain.inc",
             ROOT / "build/integrated/kernel/.config",
             *(p for p in DRIVER.iterdir() if p.suffix in (".inc", ".h", ".c"))]
    return {str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in files}


def kernel():
    if not TREE.exists():
        shutil.copytree(ROOT / "vendor/linux", TREE, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    # Refresh the patched ext4 sources from the baseline, including on a rebuild.
    for line in PATCH.read_text().splitlines():
        if line.startswith("+++ b/fs/"):
            name = line.removeprefix("+++ b/")
            shutil.copy2(ROOT / "vendor/linux" / name, TREE / name)
    patch = ["patch", "--batch", "--fuzz=0", "-p1", "-i", PATCH]
    if subprocess.run([*patch, "-R", "--forward", "--dry-run"], cwd=TREE,
                      stdout=subprocess.DEVNULL).returncode:
        subprocess.run([*patch, "--forward"], cwd=TREE, check=True)
    target = TREE / "drivers/block/idax"
    for src in DRIVER.iterdir():
        if src.suffix in (".h", ".inc", ".c"):
            shutil.copy2(src, target / src.name)
    shutil.copy2(DRIVER / "native_cache.h", TREE / "include/linux/idax_native_cache.h")
    (BUILD / "build/integrated/patches").mkdir(parents=True, exist_ok=True)
    adapter = importlib.util.spec_from_file_location("guest", ROOT / "scripts/apply-guest.py")
    guest = importlib.util.module_from_spec(adapter)
    adapter.loader.exec_module(guest)
    guest.ROOT, guest.TARGET = BUILD, target
    guest.LAST = BUILD / "build/integrated/guest-integration-last"
    if not (BUILD / "src").exists():
        (BUILD / "src").symlink_to(ROOT / "src")
    guest.main()
    OUT.mkdir(exist_ok=True)
    shutil.copy2(ROOT / "build/integrated/kernel/.config", OUT / ".config")
    for goal in ("olddefconfig", "vmlinux"):
        subprocess.run(["make", "-s", "-j40", "-C", TREE, "O=" + str(OUT), goal], check=True)
    (OUT / "inputs.json").write_text(json.dumps(inputs(), sort_keys=True))


def probe():
    dest = BUILD / "probe"
    dest.mkdir(exist_ok=True)
    shutil.copy2(HERE / "sectors.c", dest)
    (dest / "Makefile").write_text("obj-m := sectors.o\n")
    shutil.copy2(OUT / "vmlinux.symvers", OUT / "Module.symvers")
    args = ["make", "-s", "-j4", "-C", TREE, "O=" + str(OUT)]
    subprocess.run([*args, "modules_prepare"], check=True)
    subprocess.run([*args, "M=" + str(dest), "modules"], check=True)


def install():
    parent = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if inputs() != json.loads((OUT / "inputs.json").read_bytes()):
        raise ValueError("rebuild the guest after source changes")
    with TemporaryDirectory(dir=BUILD) as tmp:
        stage = Path(tmp) / "integrated"
        shutil.copytree(BASE, stage, symlinks=True)
        shutil.copy2(OUT / "vmlinux", stage / "kernel/vmlinux")
        records = manifest.artifacts(stage, "integrated")
        info = dict(parent, parent_build_id=parent["build_id"], artifacts=records,
                    elf_ids=manifest.elf_ids(stage, records), optimization_inputs=inputs())
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        stage.rename(BUILD / "integrated")
    print(manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)["build_id"])


if __name__ == "__main__":
    steps = {f.__name__: f for f in (kernel, probe, install)}
    parser = argparse.ArgumentParser()
    parser.add_argument("parts", nargs="*")
    BUILD.mkdir(exist_ok=True)
    for part in parser.parse_args().parts or steps:
        steps[part]()
