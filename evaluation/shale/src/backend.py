"""Unprivileged KVM backend for the shared offline Replay scheduler."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time

from evaluation.workloads.runner.vm.damon import boot_args, _params
from evaluation.shale.src import vm
from evaluation.shale.src.build import HERE, KERNEL
from evaluation.shale.src.index import seal


INIT = '''#!/bin/sh
export PATH=/bin
fail() { echo "SMOKE_FAIL $1"; sleep 60; exit 1; }
mount -t devtmpfs devtmpfs /dev || fail devtmpfs
mount -t proc proc /proc || fail proc
mount -t sysfs sysfs /sys || fail sysfs
if grep -q 'testdrive=pmem' /proc/cmdline; then
    i=0
    while [ ! -b /dev/pmem0 ] && [ "$i" -lt 150 ]; do sleep .05; i=$((i+1)); done
    mount -t ext4 -o dax=always /dev/pmem0 /mnt || fail pmem
else
    mount -t ext4 /dev/vda /mnt || fail blk
fi
mkdir -p /mnt/opt/asb-input /mnt/probe/input /mnt/probe/work || fail dirs
cp /payload/* /mnt/opt/asb-input/ || fail copy
for fs in proc sys dev; do
    mount --bind /$fs /mnt/$fs || fail bind
done
mkdir -p /mnt/dev/pts /mnt/dev/shm /mnt/run || fail dev
mount -t devpts -o gid=5,mode=620,ptmxmode=0666 devpts /mnt/dev/pts || fail devpts
mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs /mnt/dev/shm || fail shm
mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs /mnt/run || fail run
mkdir -p /mnt/run/lock
ln -sf /proc/self/fd /mnt/dev/fd
ln -sf /proc/self/fd/0 /mnt/dev/stdin
ln -sf /proc/self/fd/1 /mnt/dev/stdout
ln -sf /proc/self/fd/2 /mnt/dev/stderr
echo 128 >/proc/sys/vm/percpu_pagelist_high_fraction || fail pagelist
ip link set lo up || fail lo
# Some OCI images contain an empty /etc/hosts. Node's redirect tests use
# "localhost" even with all external communication disabled.
if ! grep -qw localhost /mnt/etc/hosts; then
    echo '127.0.0.1 localhost' >> /mnt/etc/hosts || fail hosts
    echo '::1 localhost' >> /mnt/etc/hosts || fail hosts
fi
export PATH=IMAGE_PATH HOME=/root
/bin/chroot /mnt python3 /opt/asb-input/guest_rpc.py
fail server
'''


def config(directory, base, task, dax):
    if task.get('uploads') or task.get('uid', 0) != 0:
        raise ValueError('unsupported task inputs')
    spec = task['spec']
    if base['task'] != spec['task_id'] or base['image'] != spec['image']:
        raise ValueError('wrong task base')
    args = boot_args(spec['memory_mib'])
    if any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_./:' for c in base['path']):
        raise ValueError('unexpected image PATH')
    root = directory / 'initramfs'
    for d in ['bin', 'proc', 'dev', 'sys', 'mnt', 'payload']:
        (root / d).mkdir(parents=True)
    shutil.copy2('/usr/bin/busybox', root / 'bin/busybox')
    for command in ('sh', 'mount', 'sleep', 'cat', 'grep', 'chroot', 'cp', 'mkdir', 'ip', 'ln'):
        (root / 'bin' / command).symlink_to('busybox')
    (root / 'init').write_text(INIT.replace('IMAGE_PATH', base['path']))
    (root / 'init').chmod(0o755)
    shutil.copy2(HERE / 'guest_rpc.py', root / 'payload')
    shutil.copy2(HERE.parents[1] / 'workloads/runner/vm/guest_shell.py', root / 'payload')
    options = dict(path=base['path'], cwd=task['cwd'], env=task['env'], bootstrap=task['bootstrap'],
                   params=[*_params(args), 'damon_reclaim.kdamond_pid'])
    (root / 'payload/launch.json').write_text(json.dumps(options))
    with (directory / 'initrd').open('xb') as output:
        subprocess.run(['cpio', '-o', '-H', 'newc', '--quiet'], cwd=root, stdout=output, check=True,
                       input=''.join(f'{p.relative_to(root)}\n' for p in sorted(root.rglob('*'))).encode())
    return {
        'boot-source': dict(kernel_image_path=str(KERNEL), initrd_path=str(directory / 'initrd'),
                            boot_args=args + ' rdinit=/init testdrive=' + ('pmem' if dax else 'block')),
        'machine-config': dict(vcpu_count=spec['vcpu'], mem_size_mib=spec['memory_mib'],
                               smt=False, track_dirty_pages=True),
        'balloon': dict(amount_mib=0, deflate_on_oom=True, free_page_reporting=True),
        'vsock': dict(guest_cid=3, uds_path='shell.sock'),
        'drives': [] if dax else [dict(drive_id='work', path_on_host='upper.raw',
                                       is_root_device=False, is_read_only=False,
                                       direct=True, cache_type='Writeback', io_engine='Sync')],
        'pmem': [dict(id='work', path_on_host='upper.raw', read_only=False)] if dax else [],
    }


def rpc(folder, payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(payload.get('timeout', 10) + 10)
        vm.connect(sock, folder, 'shell.sock')
        sock.sendall(b'CONNECT 4455\n')
        with sock.makefile('rb') as f:
            if not f.readline(64).startswith(b'OK '):
                raise RuntimeError('vsock connection failed')
            sock.sendall(json.dumps(payload).encode() + b'\n')
            response = json.loads(f.readline(8 << 20))
            if 'error' in response:
                raise RuntimeError(response['error'])
            return response


class Backend:
    def __init__(self, directory, image, task, dax):
        if os.getuid() == 0:
            raise RuntimeError('run prototype VMM as an ordinary KVM user')
        self.directory = directory.resolve()
        self.image = image.resolve()
        self.base = json.loads((image / 'base.json').read_text())
        self.cfg = config(directory, self.base, task, dax)
        self.live = {}
        self.sealed = set()
        self.records = {}
        self.dax = dax
        self.monitor = None

    async def _open(self, parent=None):
        sid = f'vm-{len(self.records)+1:06d}'
        folder = self.directory / sid
        rec = self.records[sid] = dict(start_ns=time.monotonic_ns(), parent=parent)
        src = self.directory / parent if parent else None
        index = src / 'index' if src else self.image / 'base'
        context = vm.start(folder, index, self.cfg, src, self.base['bytes'])
        opening = asyncio.create_task(asyncio.to_thread(context.__enter__))
        try:
            proc = await asyncio.shield(opening)
        except asyncio.CancelledError:
            await opening
            await asyncio.to_thread(context.__exit__, None, None, None)
            raise
        self.live[sid] = context
        try:
            rec.update(pid=proc.pid, upper_inode=(folder / 'upper.raw').stat().st_ino,
                       storage=vm.evidence(proc.pid, folder, index, src, self.dax))
            ping = await asyncio.to_thread(rpc, folder, {'ping': True})
            params = dict(ping['params'])
            if int(params.pop('damon_reclaim.kdamond_pid')) <= 0 or params != _params(self.cfg['boot-source']['boot_args']):
                raise RuntimeError('DAMON or page reporting mismatch')
            if ('dax=always' in ping['root']) != self.dax:
                raise RuntimeError('unexpected filesystem mode')
            if parent:
                rec['parent_ram_inode'] = (src / 'memory').stat().st_ino
                if (ping['shell_pid'] != self.records[parent]['guest']['shell_pid']
                        or rec['parent_ram_inode'] != self.records[parent]['ram_inode']):
                    raise RuntimeError('missing inherited shell or RAM')
            rec.update(guest=ping, executable_ns=time.monotonic_ns())
            return sid
        except BaseException:
            await self.delete(sid)
            raise

    async def create(self, task):
        return await self._open()

    async def snapshot(self, sid):
        rec = self.records[sid]
        parent = rec['parent']
        folder = self.directory / sid
        rec['snapshot_begin_ns'] = time.monotonic_ns()
        rec.update(await asyncio.to_thread(vm.snapshot, folder, self.directory / parent if parent else None))
        rec.update(snapshot_end_ns=time.monotonic_ns(), ram_inode=(folder / 'memory').stat().st_ino,
                   ram_bytes=(folder / 'memory').stat().st_blocks * 512)
        self.sealed.add(sid)
        return sid

    async def fork(self, snapshot):
        if snapshot in self.live or snapshot not in self.sealed:
            raise RuntimeError('snapshot not sealed and retired')
        return await self._open(snapshot)

    async def exec(self, sid, step):
        if sid not in self.live or sid in self.sealed:
            raise RuntimeError('inactive VM')
        return await asyncio.to_thread(rpc, self.directory / sid, step)

    async def delete(self, sid):
        rec = self.records[sid]
        if self.monitor:
            self.monitor.sample('before_delete:' + sid)
        closing = asyncio.create_task(asyncio.to_thread(self.live.pop(sid).__exit__, None, None, None))
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await closing
            raise
        rec['exit_ns'] = time.monotonic_ns()
        folder = self.directory / sid
        if sid in self.sealed:
            base = self.directory / rec['parent'] / 'index' if rec['parent'] else self.image / 'base'
            rec['sealed_pages'] = await asyncio.to_thread(seal, folder / 'index', folder / 'upper.raw', base)
            rec['index_ready_ns'] = time.monotonic_ns()
        else:
            (folder / 'upper.raw').unlink()

    async def delete_snapshot(self, snapshot):
        if any(self.records[sid]['parent'] == snapshot for sid in self.live):
            raise RuntimeError('snapshot has live dependents')
        self.sealed.remove(snapshot)
        # A later descendant may still reference the sealed disk through the
        # composed index, but its RAM is self-contained.
        for name in ('state', 'memory', 'private.bin'):
            (self.directory / snapshot / name).unlink()
        self.records[snapshot]['release_ns'] = time.monotonic_ns()
