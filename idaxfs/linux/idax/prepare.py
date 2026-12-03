#!/usr/bin/env python3
"""Install tracked sources and idempotently apply the current functional patches."""
from pathlib import Path
import fcntl
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]


def copy_changed(source, destination):
    if not destination.exists() or source.read_bytes() != destination.read_bytes():
        shutil.copyfile(source, destination)
        shutil.copymode(source, destination)


def kernel_series(tree, paths):
    """Reconstruct from the pinned upstream tree; overlapping patches are safe.

    Accept upstream, a known prefix, or the completed current series, so local edits are
    never silently overwritten. Compare bytes, with no digest bookkeeping.
    """
    names = sorted({line[6:] for path in paths for line in path.read_text().splitlines()
                    if line.startswith('+++ b/')})
    known = {name: [] for name in names}
    with tempfile.TemporaryDirectory(prefix='idax-kernel-') as directory:
        staging = Path(directory)
        for name in names:
            source = subprocess.check_output(['git', '-C', str(tree), 'show', f'HEAD:{name}'])
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source)
            known[name].append(source)
        for path in paths:
            subprocess.run(['git', 'apply', str(path)], cwd=staging, check=True)
            for name in names:
                known[name].append((staging / name).read_bytes())
        for name in names:
            if (tree / name).read_bytes() not in known[name]:
                raise RuntimeError(f'Unrecognized local kernel edit: {name}; preserve it before prepare')
        for name in names:
            final = (staging / name).read_bytes()
            if (tree / name).read_bytes() != final:
                (tree / name).write_bytes(final)


def main():
    kernel = ROOT / "linux/vendor/linux"
    qemu = ROOT / "linux/vendor/qemu"
    kernel_series(kernel, [ROOT / name for name in (
        'linux/patches/linux-build.patch',
        'linux/patches/linux-filesystem.patch',
        'linux/patches/linux-memory.patch',
        'linux/host-kvm/kvm-source-mapping.patch')])
    kernel_series(qemu, [ROOT / 'linux/patches/qemu-idax.patch'])
    target = kernel / "drivers/block/idax"
    target.mkdir(exist_ok=True)
    for source in (ROOT / "linux/idax").iterdir():
        if source.suffix in ('.c', '.h', '.inc') or source.name == 'Makefile':
            copy_changed(source, target / source.name)
    copy_changed(ROOT / "linux/idax/native_cache.h", kernel / "include/linux/idax_native_cache.h")
    copy_changed(ROOT / 'linux/host-kvm/idax_hints.h', kernel / 'arch/x86/kvm/idax_hints.h')
    copy_changed(ROOT / "linux/qemu/idax.c", qemu / "hw/misc/idax.c")
    for source in (ROOT / 'linux/qemu').glob('*.inc'):
        copy_changed(source, qemu / 'hw/misc' / source.name)
    copy_changed(ROOT / "linux/idax/protocol.h", qemu / "hw/misc/idax-protocol.h")
    copy_changed(ROOT / "linux/qemu/idax.json", qemu / "qapi/idax.json")


if __name__ == "__main__":
    (ROOT / 'build').mkdir(exist_ok=True)
    with (ROOT / 'build/source-prepare.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        main()
