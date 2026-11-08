#!/usr/bin/env python3
"""An un-synced ext4 namespace and data cut, inspected outside the guest."""
import ctypes as C
import importlib.util
import json
import os
from pathlib import Path
import time
import errno
import struct
import sys
sys.path.insert(0, '/host/tests/guest/seal')
from pool_prepare import prepare_file, transition_stats

spec = importlib.util.spec_from_file_location('seal_helpers', '/host/tests/guest/seal/guest_test.py')
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)


class Change(C.Structure):
    _fields_ = [('logical', C.c_uint64), ('offset', C.c_uint64)]


class MemoryBlock(C.Structure):
    _fields_ = [('logical', C.c_uint64), ('members', C.c_uint64), ('dirty', C.c_uint64)]


def emit(marker, value):
    print('P17M_' + marker, json.dumps(value), flush=True)


def main():
    params = dict(v.split('=', 1) for v in Path('/proc/cmdline').read_text().split() if '=' in v)
    work = Path('/host') / params['idax.run']
    ctl = os.open('/dev/idax-control', os.O_RDWR)
    view = s.create(ctl, s.wait_file(work / 'table1.json'))
    shared_mib = int(params.get('idax.shared_mib', '0'))
    if params.get('idax.restore') == '1':
        if shared_mib:
            s.a10.attach(ctl, view, '/dev/vdb')
            s.ioctl(ctl, 14, s.Resident(view, 0, (shared_mib + 64) * 256), False)
            s.attach(ctl, view, s.wait_file(work / 'pool1.json'))
        root = Path('/run/restored-memory')
        root.mkdir()
        s.run('mount', '-t', 'ext4', '-o', 'dax=always' if shared_mib else 'ro,noload,dax=always',
              f'/dev/idax{view}', str(root))
        fd = os.open(root / 'dir/payload', os.O_RDWR if shared_mib else os.O_RDONLY)
        size = shared_mib << 20 if shared_mib else 8*s.PAGE
        mapped = s.Mapping(fd, size)
        assert mapped.read()[37:43] == b'MEMORY'
        assert (root / 'newdir/renamed').read_bytes() == b'N' * (4096+97)
        def identities():
            with open('/proc/self/pagemap', 'rb', buffering=0) as pm:
                entries = struct.unpack(f'{size // s.PAGE}Q', os.pread(pm.fileno(), size // s.PAGE * 8,
                    mapped.address // s.PAGE * 8))
            assert all(e >> 63 for e in entries)
            return dict(gfns=[e & ((1 << 55)-1) for e in entries])
        if shared_mib:
            expected = bytearray(b'P' * size)
            expected[37:43] = b'MEMORY'
            expected[s.PAGE+19:s.PAGE+27] = b'mmap-cut'
            assert mapped.read() == expected
        emit('RESTORED', identities() if shared_mib else {})
        if shared_mib:
            s.wait_file(work / 'durable-ready.json')
            assert mapped.read() == expected
            emit('DURABLE_READ', identities())
            s.wait_file(work / 'cow.json')
            private = bytes([65 + int(params['idax.branch'])]) * (4 << 20)
            assert os.pwrite(fd, private, 0) == len(private)
            os.fsync(fd)
            expected[:len(private)] = private
            assert mapped.read() == expected
            emit('PRIVATE', identities())
        s.wait_file(work / 'done.json')
        if not shared_mib:
            assert mapped.read()[37:43] == b'MEMORY'
        mapped.close()
        os.close(fd)
        s.run('umount', str(root))
        s.destroy(ctl, view)
        os.close(ctl)
        return
    s.a10.attach(ctl, view, '/dev/vdb')
    s.ioctl(ctl, 14, s.Resident(view, 0, (shared_mib + 64) * 256 if shared_mib else 8192), False)
    binding = s.wait_file(work / 'pool1.json')
    s.attach(ctl, view, binding)
    root = s.a10.mount(f'/dev/idax{view}', 'memory')
    Path('/sys/module/upper/parameters/background_enabled').write_text('0')
    fd = os.open(root / 'dir/payload', os.O_RDWR)
    os.fsync(fd)
    if not shared_mib:
        # pread seeds the layout cache before any file PTE/DAX entry exists.
        emit('PREPARE_EMPTY_INDEX', prepare_file(ctl, view, binding, fd, 8*s.PAGE))
    if shared_mib:
        for offset in range(0, shared_mib << 20, 1 << 20):
            assert os.pwrite(fd, b'P' * (1 << 20), offset) == 1 << 20
    (root / 'newdir').mkdir()
    newfd = os.open(root / 'newdir/old', os.O_CREAT | os.O_RDWR, 0o640)
    os.pwrite(newfd, b'N' * 8192, 0)
    os.rename(root / 'newdir/old', root / 'newdir/renamed')
    os.link(root / 'newdir/renamed', root / 'newdir/hardlink')
    os.symlink('renamed', root / 'newdir/link')
    (root / 'newdir/deleted').write_bytes(b'delete')
    os.unlink(root / 'newdir/deleted')
    os.ftruncate(newfd, 4096 + 97)
    os.pwrite(fd, b'MEMORY', 37)
    mapped = s.a11.Shared(fd, 8 * s.PAGE)
    mapped.write(s.PAGE + 19, b'mmap-cut')
    assert os.pread(fd, 6, 37) == b'MEMORY'
    capacity = s.a10.status(ctl, view)['private_pages'] + 64
    members = (Change * capacity)()
    result = s.command(ctl, 29, view, 2, entries=C.addressof(members), count=capacity)
    registered = [p.logical for p in members[:result.count]]
    def compact(number):
        blocks = (MemoryBlock * capacity)()
        value = s.command(ctl, number, view, 2, entries=C.addressof(blocks), count=capacity)
        rows = [(b.logical, b.members, b.dirty) for b in blocks[:value.count]]
        all_pages = [logical + n * s.PAGE for logical, mask, _ in rows for n in range(64) if mask & (1 << n)]
        dirty = [logical + n * s.PAGE for logical, _, mask in rows for n in range(64) if mask & (1 << n)]
        assert value.scanned_inodes == len(all_pages)
        return rows, all_pages, dirty
    assert set(registered) <= set(compact(30)[1])
    s.expect_error(lambda: s.command(ctl, 30, view, 3), {errno.EINVAL})
    class Range(C.Structure):
        _fields_ = [('extent', s.Extent), ('physical', C.c_uint64)]
    initial = (Range * len(registered))(*[Range(s.Extent(p, binding['offset']+p, s.PAGE,
        binding['index'], binding['generation']), p) for p in registered])
    s.command(ctl, 20, view, 2, entries=C.addressof(initial), count=len(initial),
              scanned_inodes=1, sealed_layer=binding['layer'])
    emit('DIRTY', {})
    s.wait_file(work / 'cut.json')
    started = time.perf_counter_ns()
    prep = s.command(ctl, 26, view, 2, fd=fd)
    prepared_after = transition_stats(ctl, view)
    assert prepared_after['pending'] == 0
    emit('PREPARED_RELEASED', prepared_after)
    changes = (Change * prep.count)()
    s.command(ctl, 28, view, 2, entries=C.addressof(changes), count=prep.count)
    blocks, compact_pages, compact_dirty = compact(31)
    assert compact_pages == [p.logical for p in changes]
    assert compact_dirty == [p.logical for p in changes if p.offset]
    assert compact(31) == (blocks, compact_pages, compact_dirty)
    s.expect_error(lambda: s.command(ctl, 31, view, 1), {errno.ESTALE})
    s.expect_error(lambda: s.command(ctl, 30, view, 2), {errno.EINVAL})
    emit('CUT', dict(pages=[p.logical for p in changes], registered=registered,
                    dirty=[p.logical for p in changes if p.offset],
                    compact_blocks=len(blocks), compact_replay=True,
                    prepare_ns=time.perf_counter_ns()-started))
    s.wait_file(work / 'verified.json')
    if params.get('idax.persist') == '1':
        frame = s.wait_file(work / 'reserved.json')
        ranges = (Range * len(frame['ranges']))(*[Range(s.Extent(*r[:5]), r[5]) for r in frame['ranges']])
        s.command(ctl, 20, view, 2, entries=C.addressof(ranges), count=len(ranges),
                  scanned_inodes=frame['revision'], sealed_layer=frame['layer'])
        s.command(ctl, 7, view, 2)
        emit('DETACHED', {})
        install = s.wait_file(work / 'install.json')
        fresh = os.open('/dev/vdb', os.O_RDWR)
        s.command(ctl, 21, view, 2, fd=fresh, count=prep.count, scanned_inodes=frame['revision'],
                  sealed_layer=frame['layer'])
        os.close(fresh)
        s.attach(ctl, view, install['next_pool'])
        s.command(ctl, 10, view, 2)
        emit('RESUMED', dict(resume_ns=time.time_ns()))
        s.expect_error(lambda: s.command(ctl, 26, view, 3, fd=fd), {errno.EBUSY})
        snapshot_id = s.create(ctl, s.wait_file(work / 'snapshot.json'))
        snapshot_root = Path('/run/memory-snapshot')
        snapshot_root.mkdir()
        s.run('mount', '-t', 'ext4', '-o', 'ro,noload,dax=always',
              f'/dev/idax{snapshot_id}', str(snapshot_root))
        assert (snapshot_root / 'newdir/renamed').read_bytes() == b'N' * (4096+97)
        os.pwrite(fd, b'Q-next', 37)
        assert (snapshot_root / 'dir/payload').read_bytes()[37:43] == b'MEMORY'
        emit('ISOLATED', {})
        s.wait_file(work / 'sync.json')
        emit('FSYNC_START', {})
        sync_kind = params.get('idax.sync_kind', 'fsync')
        if sync_kind == 'fdatasync':
            os.fdatasync(fd)
        elif sync_kind == 'dsync':
            syncfd = os.open(root / 'dir/payload', os.O_RDWR | os.O_DSYNC)
            assert os.pwrite(syncfd, b'Q-next', 37) == 6
            os.close(syncfd)
        elif sync_kind == 'block':
            syncfd = os.open(f'/dev/idax{view}', os.O_RDWR)
            os.fsync(syncfd)
            os.close(syncfd)
        else:
            os.fsync(fd)
        emit('FSYNC_DONE', {})
        s.wait_file(work / 'durable.json')
        s.command(ctl, 27, view, 2)
        s.command(ctl, 27, view, 2)
        s.expect_error(lambda: s.command(ctl, 27, view, 1), {errno.ESTALE})
        s.run('umount', str(snapshot_root))
        s.destroy(ctl, snapshot_id)
    else:
        s.command(ctl, 11, view, 2)
        assert os.pread(fd, 6, 37) == b'MEMORY'
    os.pwrite(fd, b'after', 37)
    os.fsync(fd)
    mapped.close()
    os.close(newfd)
    os.close(fd)
    s.run('umount', str(root))
    s.run('e2fsck', '-fn', f'/dev/idax{view}')
    s.destroy(ctl, view)
    os.close(ctl)


if __name__ == '__main__':
    main()
