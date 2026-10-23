#!/usr/bin/env python3
"""Install tracked sources and idempotently apply the small upstream patches."""
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def patch(tree, path):
    command = ["git", "-C", str(tree), "apply"]
    if subprocess.run(command + ["--reverse", "--check", str(path)],
                      capture_output=True).returncode == 0:
        return
    subprocess.run(command + ["--check", str(path)], check=True)
    subprocess.run(command + [str(path)], check=True)


def main():
    kernel = ROOT / "linux/vendor/linux"
    qemu = ROOT / "linux/vendor/qemu"
    patch(kernel, ROOT / "linux/patches/0001-idax-shared-read-only.patch")
    patch(kernel, ROOT / "linux/patches/0003-mm-folio-nid-read-once.patch")
    patch(kernel, ROOT / "linux/patches/0004-idax-private-block-cow.patch")
    patch(qemu, ROOT / "linux/patches/0002-qemu-idax-build.patch")
    target = kernel / "drivers/block/idax"
    target.mkdir(exist_ok=True)
    for name in ("idax.c", "upper.c", "upper.h", "protocol.h", "uapi.h", "Makefile"):
        shutil.copy2(ROOT / "linux/idax" / name, target / name)
    shutil.copy2(ROOT / "linux/qemu/idax.c", qemu / "hw/misc/idax.c")
    shutil.copy2(ROOT / "linux/idax/protocol.h", qemu / "hw/misc/idax-protocol.h")
    shutil.copy2(ROOT / "linux/qemu/idax.json", qemu / "qapi/idax.json")


if __name__ == "__main__":
    main()
