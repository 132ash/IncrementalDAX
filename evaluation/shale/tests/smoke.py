"""Exercise two research storage paths using a trusted offline initramfs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import time

from evaluation.workloads.runner.vm.damon import STATIC_ARGS
from evaluation.shale.src.build import BUILD, HERE, KERNEL, digest
from evaluation.shale.src.index import seal
from evaluation.shale.src.vm import FIRECRACKER, evidence, snapshot, start, wait_for

BASE = HERE.parent / '.artifacts'
DEVICE_BYTES = 128 << 20
RAM_MIB = 512
INIT = '''#!/bin/sh
export PATH=/bin
fail() { echo "SMOKE_FAIL $1"; sleep 60; exit 1; }
mount -t devtmpfs devtmpfs /dev || fail devtmpfs
mount -t proc proc /proc || fail proc
mount -t sysfs sysfs /sys || fail sysfs
if grep -q 'testdrive=pmem' /proc/cmdline; then
    dax=1
    i=0
    while [ ! -b /dev/pmem0 ] && [ "$i" -lt 100 ]; do sleep .05; i=$((i+1)); done
    mount -t ext4 -o dax=always /dev/pmem0 /mnt || fail pmem
else
    dax=0
    mount -t ext4 /dev/vda /mnt || fail blk
fi
cat /proc/mounts
echo SMOKE_READY
while read prior branch; do
    params=/sys/module/damon_reclaim/parameters
    pid=$(cat $params/kdamond_pid)
    [ "$(cat $params/enabled)" = Y ] && [ "$pid" -gt 0 ] || fail damon
    echo "DAMON pid=$pid end=$(cat $params/monitor_region_end)"
    /probe "$dax" "$prior" "$branch" || fail probe
    echo "SMOKE_OK $prior $branch"
done
fail input
'''


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def fixture(path):
    root = path / 'root'
    for d in ['bin', 'proc', 'dev', 'sys', 'mnt']:
        (root / d).mkdir(parents=True)
    shutil.copy2('/usr/bin/busybox', root / 'bin/busybox')
    for command in ('sh', 'mount', 'sleep', 'cat', 'grep'):
        (root / 'bin' / command).symlink_to('busybox')
    (root / 'init').write_text(INIT)
    (root / 'init').chmod(0o755)
    run('gcc', '-Wall', '-Wextra', '-Werror', '-O2', '-static', '-o', root / 'probe',
        Path(__file__).with_name('check_files.c'))
    with (path / 'initrd').open('xb') as output:
        run('cpio', '-o', '-H', 'newc', '--quiet', cwd=root, stdout=output,
            input=''.join(f'{p.relative_to(root)}\n' for p in sorted(root.rglob('*'))).encode())
    disk = path / 'base.raw'
    with disk.open('xb') as f:
        f.truncate(DEVICE_BYTES)
    (path / 'input').mkdir()
    (path / 'input/base').write_bytes(b'B' * (4 << 20))
    run('mkfs.ext4', '-q', '-F', '-b', '4096', '-d', path / 'input', disk)
    seal(path / 'base', disk)


def config(path, dax):
    cmdline = ('console=ttyS0 reboot=k panic=-1 pci=off rdinit=/init ' + STATIC_ARGS +
               ' damon_reclaim.monitor_region_start=4096 '
               f'damon_reclaim.monitor_region_end={RAM_MIB << 20} '
               'testdrive=' + ('pmem' if dax else 'block'))
    return {
        'boot-source': dict(kernel_image_path=str(KERNEL), initrd_path=str(path / 'initrd'),
                            boot_args=cmdline),
        'machine-config': dict(vcpu_count=2, mem_size_mib=RAM_MIB, smt=False, track_dirty_pages=True),
        'balloon': dict(amount_mib=0, deflate_on_oom=True, free_page_reporting=True),
        'drives': [] if dax else [dict(drive_id='work', path_on_host='upper.raw',
                                       is_root_device=False, is_read_only=False,
                                       direct=True, cache_type='Writeback', io_engine='Sync')],
        'pmem': [dict(id='work', path_on_host='upper.raw', read_only=False)] if dax else [],
    }


def execute(directory, name, prior, branch, cfg, parent=None, keep=False):
    folder = directory / name
    index = parent / 'index' if parent else directory.parent / 'base'
    rec = dict(name=name, inherited=prior, written=branch, begin_ns=time.monotonic_ns())
    with start(folder, index, cfg, parent, DEVICE_BYTES) as proc:
        rec.update(pid=proc.pid, executable_ns=time.monotonic_ns())
        rec['storage'] = evidence(proc.pid, folder, index, parent, bool(cfg['pmem']))
        proc.stdin.write(f'{prior} {branch}\n'.encode())
        proc.stdin.flush()
        wait_for(proc, folder, f'SMOKE_OK {prior} {branch}')
        rec['done_ns'] = time.monotonic_ns()
        if keep:
            rec.update(snapshot(folder, parent))
            time.sleep(.1)
    rec['exit_ns'] = time.monotonic_ns()
    rec['upper_inode'] = (folder / 'upper.raw').stat().st_ino
    if keep:
        rec['ram_inode'] = (folder / 'memory').stat().st_ino
        rec['pages'] = seal(folder / 'index', folder / 'upper.raw', index)
    if parent:
        rec['parent_ram_inode'] = (parent / 'memory').stat().st_ino
    if cfg['pmem']:
        log = (folder / 'console.log').read_text(errors='replace')
        rec['copy_up_count'] = log.count('shale: copy-up')
        if not rec['copy_up_count']:
            raise RuntimeError('no file-backed copy-up observed')
    (folder / 'receipt.json').write_text(json.dumps(rec, indent=2))
    return rec


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--batch', required=True)
    parser.add_argument('--mode', choices=['shale-seal', 'shale-blk'])
    args = parser.parse_args()
    if not args.batch.isascii() or not args.batch.replace('-', '').isalnum() or args.batch == 'build':
        parser.error('use an unused alphanumeric batch name')
    if Path('/sys/kernel/mm/ksm/run').read_text().strip() != '0':
        raise ValueError('requires KSM off')
    path = BASE / args.batch
    path.mkdir()
    manifest = json.loads((BUILD / 'manifest.json').read_text())
    for f in [FIRECRACKER, KERNEL, HERE / 'layers.rs', HERE / 'build.py']:
        if digest(f) != manifest['sha256'][f.name]:
            raise RuntimeError(f'rebuild required, changed {f.name}')
    fixture(path)
    for mode in ([args.mode] if args.mode else ['shale-blk', 'shale-seal']):
        cfg = config(path, mode == 'shale-seal')
        directory = path / mode
        directory.mkdir()
        parent = directory / 'parent'
        rows = [execute(directory, 'parent', '0', 'P', cfg, keep=True)]
        before = digest(parent / 'upper.raw')
        rows.append(execute(directory, 'trunk', 'P', 'T', cfg, parent, keep=True))
        with ThreadPoolExecutor(3) as pool:
            rows.extend(pool.map(lambda b: execute(directory, b, 'P', b, cfg, parent), 'ABC'))
        if digest(parent / 'upper.raw') != before or len({r['upper_inode'] for r in rows}) != 5:
            raise RuntimeError('parent contents or private layer identity changed')
        if max(r['executable_ns'] for r in rows[2:]) >= min(r['exit_ns'] for r in rows[2:]):
            raise RuntimeError('three child VMs did not overlap')
        # Also exercise a second-generation Diff. Its disk must still include
        # untouched pages from the base, parent and first-generation trunk.
        rows.append(execute(directory, 'grandchild', 'T', 'G', cfg, directory / 'trunk'))
        if rows[-1]['parent_ram_inode'] != rows[1]['ram_inode']:
            raise RuntimeError('wrong second-generation RAM source')
        output = dict(kind='correctness-only', mode=mode, build=manifest, parent_sha256=before,
                      config=cfg, runs=rows)
        (directory / 'receipt.json').write_text(json.dumps(output, indent=2))
        print(mode, 'PASS', flush=True)


if __name__ == '__main__':
    main()
