#!/usr/bin/env python3
"""Install tracked sources and idempotently apply the small upstream patches."""
from pathlib import Path
import fcntl
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = {'0035-ext4-orphan-serialization.patch':
              ROOT / 'linux/patches/migrations/lazy-mmap-to-direct.patch'}


def copy_changed(source, destination):
    if not destination.exists() or source.read_bytes() != destination.read_bytes():
        shutil.copyfile(source, destination)
        shutil.copymode(source, destination)


def patch(tree, path):
    command = ["git", "-C", str(tree), "apply"]
    if subprocess.run(command + ["--reverse", "--check", str(path)],
                      capture_output=True).returncode == 0:
        return
    subprocess.run(command + ["--check", str(path)], check=True)
    subprocess.run(command + [str(path)], check=True)


def kernel_series(tree, paths, migrations=None):
    """Reconstruct from the pinned upstream tree; overlapping patches are safe.

    Accept upstream, a known prefix, or a completed prior series, so local edits are
    never silently overwritten. Compare bytes, with no digest bookkeeping.
    """
    migrations = migrations or {}
    names = sorted({line[6:] for path in [*paths, *migrations.values()] for line in path.read_text().splitlines()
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
            if path.name in migrations:
                migration = str(migrations[path.name])
                subprocess.run(['git', 'apply', '--reverse', migration], cwd=staging, check=True)
                for name in names:
                    known[name].append((staging / name).read_bytes())
                subprocess.run(['git', 'apply', migration], cwd=staging, check=True)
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
    kernel_series(kernel, [ROOT / 'linux/patches' / name for name in (
        '0001-idax-shared-read-only.patch', '0003-mm-folio-nid-read-once.patch',
        '0004-idax-private-block-cow.patch', '0005-idax-hybrid-mmap.patch',
        '0006-idax-checkpoint.patch', '0007-idax-resident-handoff.patch',
        '0008-idax-mmap-writeback-gate.patch',
        '0009-idax-batched-read-dispatch.patch',
        '0010-idax-unmapped-write-fastpath.patch',
        '0011-idax-private-file-cache.patch',
        '0012-osq-next-read-once.patch',
        '0013-idax-shared-overwrite.patch',
        '0014-idax-write-check-lock.patch',
        '0015-idax-unmapped-reclaim.patch',
        '0016-idax-write-check-fastpath.patch',
        '0017-idax-range-fsync.patch',
        '0018-idax-fsync-final-fence.patch',
        '0019-idax-shared-fault-around.patch',
        '0020-idax-sealed-first-entry.patch',
        '0022-idax-mapped-cow.patch',
        '0023-idax-memory-freeze.patch',
        '0024-idax-write-transition.patch',
        '0025-idax-write-staging.patch',
        '0026-idax-write-batches.patch',
        '0027-idax-write-prefix.patch',
        '0028-idax-shared-cache-write.patch',
        '0029-idax-fault-cache-map.patch',
        '0030-idax-private-index.patch',
        '0031-idax-batch-tlb.patch',
        '0032-idax-transition-lifecycle.patch',
        '0033-idax-mmap-observation.patch',
        '0034-kcsan-concurrent-snapshots.patch',
        '0035-ext4-orphan-serialization.patch',
        '0036-device-and-percpu-snapshots.patch',
        '0037-zone-device-flags-snapshot.patch',
        '0038-native-file-cache.patch',
        '0039-native-mapping.patch',
        '0041-native-sparse-stream.patch',
        '0042-native-catalog.patch', '0043-native-catalog-mmap-dirty.patch', '0044-native-catalog-evict.patch', '0045-native-catalog-super-layout.patch', '0046-native-catalog-reclaim.patch', '0047-native-aligned-fault-around.patch', '0048-native-active-ranges.patch', '0049-build-without-content-id.patch', '0051-kasan-stable-shadow-bounds.patch', '0052-checkpoint-page-reporting.patch')]+[ROOT / 'linux/host-kvm/0002-idax-source-prefetch.patch',
                  ROOT / 'linux/host-kvm/0003-idax-sparse-demand.patch', ROOT / 'linux/host-kvm/0004-idax-bounded-demand.patch'], MIGRATIONS)
    kernel_series(qemu, [ROOT / 'linux/patches' / name for name in (
        '0002-qemu-idax-build.patch', '0021-qemu-kvm-seal.patch',
        '0040-qemu-native-source.patch', '0050-qemu-source-window.patch')])
    target = kernel / "drivers/block/idax"
    target.mkdir(exist_ok=True)
    for name in ("idax.c", "upper.c", "upper.h", "handoff.c", "handoff.h", "view.h", "checkpoint.c", "stage.c", "ready.c", "pool.c", "mmap.c", "page_map.c", "page_map.h", "native_cache.c", "native_catalog.inc", "native_trace.h", "protocol.h", "uapi.h", "Makefile"):
        copy_changed(ROOT / "linux/idax" / name, target / name)
    copy_changed(ROOT / "linux/idax/native_cache.h", kernel / "include/linux/idax_native_cache.h")
    copy_changed(ROOT / "linux/qemu/idax.c", qemu / "hw/misc/idax.c")
    copy_changed(ROOT / "linux/idax/protocol.h", qemu / "hw/misc/idax-protocol.h")
    copy_changed(ROOT / "linux/qemu/idax.json", qemu / "qapi/idax.json")


if __name__ == "__main__":
    (ROOT / 'build').mkdir(exist_ok=True)
    with (ROOT / 'build/source-prepare.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        main()
