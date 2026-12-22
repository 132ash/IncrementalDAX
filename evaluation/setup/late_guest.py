"""Compile the opt19-next guest and matching probes in an isolated tree."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess

from . import next_build
from .late_build import BUILD, ROOT

SRC = ROOT.parent / "idaxfs/linux/late-binding"
BASE = next_build.BUILD / "vendor/linux"
TREE = BUILD / "vendor/linux"
OUT = BUILD / "kernel"
PATCH = SRC / "guest.patch"
TOUCHED = [line[6:] for line in PATCH.read_text().splitlines() if line.startswith("--- a/")]
CONFIG = next_build.GUEST / ".config"


def inputs():
    files = [Path(__file__).resolve(), *SRC.glob("*.inc"), PATCH, SRC / "idax_late.h",
             *(BASE / name for name in TOUCHED), CONFIG]
    return {str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in files}


def kernel():
    before = inputs()
    if not TREE.exists():
        shutil.copytree(BASE, TREE, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in TOUCHED:
        shutil.copy2(BASE / name, TREE / name)
    for name, folder in (("idax_late.h", "include/linux"), ("late.inc", "fs/ext4"),
                         ("late_control.inc", "drivers/block/idax")):
        shutil.copy2(SRC / name, TREE / folder)
    subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", PATCH],
                   cwd=TREE, check=True)
    OUT.mkdir(exist_ok=True)
    shutil.copy2(CONFIG, OUT / ".config")
    for goal in ("olddefconfig", "vmlinux"):
        subprocess.run(["make", "-s", "-j32", "-C", TREE, f"O={OUT}", goal], check=True)
    if inputs() != before:
        raise ValueError("guest sources changed")
    (BUILD / "guest-inputs.json").write_text(json.dumps(before, sort_keys=True))


def probes():
    old = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = BUILD, OUT
        next_build.probes(ownership=True)
    finally:
        next_build.BUILD, next_build.GUEST = old


if __name__ == "__main__":
    kernel()
    probes()
