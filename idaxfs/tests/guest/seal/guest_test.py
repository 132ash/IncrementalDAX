#!/usr/bin/env python3
"""Keep shared aliases alive across two same-PFN publications."""
import ctypes as C
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import subprocess
import errno
import multiprocessing as mp
import mmap
import struct

spec = importlib.util.spec_from_file_location('seal_mmap', '/host/tests/guest/mmap/guest_test.py')
a11 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a11)
from guest_test import PAGE, Mapping, Extent, create, destroy, ioctl, run, wait_file, expect_error
a10 = a11.a10


class Pool(C.Structure):
    _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('binding', C.c_uint64), ('generation', C.c_uint64)]


class Resident(C.Structure):
    _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('capacity', C.c_uint64)]


class Checkpoint(C.Structure):
    _fields_ = [('id', C.c_uint32), ('fd', C.c_int32), ('generation', C.c_uint64),
               ('entries', C.c_uint64), ('count', C.c_uint32), ('state', C.c_uint32),
               ('scanned_inodes', C.c_uint64), ('sealed_layer', C.c_uint64)]


def command(control, number, view, generation, **kw):
    return ioctl(control, number, Checkpoint(id=view, generation=generation, **kw))


def attach(control, view, binding):
    ioctl(control, 25, Pool(view, 0, binding['index'], binding['generation']), False)


def emit(marker, value):
    print('P17_' + marker, json.dumps(value), flush=True)


def present_pfns(mapped):
    with open('/proc/self/pagemap', 'rb', buffering=0) as stream:
        values = struct.unpack(f'{mapped.length // PAGE}Q', os.pread(stream.fileno(),
            mapped.length // PAGE * 8, mapped.address // PAGE * 8))
    return [value & ((1 << 55) - 1) if value >> 63 else None for value in values]


def fork_reader(mapped, private, connection):
    while True:
        request = connection.recv()
        if request is None:
            return
        expected, preserved = request
        if preserved is not None:
            assert [mapped.pfn(i) for i in range(8)] == preserved
        assert mapped.read() == expected
        assert private.read()[11:15] == b'anon'
        connection.send([mapped.pfn(i) for i in range(8)])


def mapped_boundaries(root):
    fd = os.open(root / 'mapped-boundaries', os.O_CREAT | os.O_RDWR, 0o600)
    assert os.pwrite(fd, b'Z' * (8*PAGE), 0) == 8*PAGE
    mapped = a11.Shared(fd, 8*PAGE)
    assert mapped.read() == b'Z' * (8*PAGE)
    barrier = mp.Barrier(3)
    children = [mp.Process(target=a11.race_writer, args=(fd, lane, barrier)) for lane in (0, 1)]
    for child in children:
        child.start()
    barrier.wait()
    for child in children:
        child.join(30)
        assert child.exitcode == 0
    assert os.pread(fd, 32, 2*PAGE+32) == bytes([31])*32
    assert os.pread(fd, 32, 2*PAGE+128) == bytes([95])*32
    assert mapped.read() == os.pread(fd, 8*PAGE, 0)
    libc = C.CDLL(None, use_errno=True)
    libc.mprotect.argtypes = (C.c_void_p, C.c_size_t, C.c_int)
    libc.pwrite.argtypes = (C.c_int, C.c_void_p, C.c_size_t, C.c_longlong)
    libc.pwrite.restype = C.c_ssize_t
    source = mmap.mmap(-1, 2*PAGE)
    source[:] = b'X'*(2*PAGE)
    address = C.addressof(C.c_char.from_buffer(source))
    pfn = mapped.pfn(0)
    assert libc.mprotect(address+PAGE, PAGE, 0) == 0
    try:
        C.set_errno(0)
        before = os.pread(fd, PAGE, 0)
        assert libc.pwrite(fd, address+PAGE, 64, 0) == -1
        assert C.get_errno() == errno.EFAULT
        assert mapped.read()[:PAGE] == before
        assert libc.pwrite(fd, address+PAGE-32, 64, 0) == 32
        assert mapped.pfn(0) == pfn
        assert os.pread(fd, 64, 0) == b'X'*32 + b'Z'*32
    finally:
        assert libc.mprotect(address+PAGE, PAGE, 3) == 0
        source.close()
    snapshot = mapped.read()
    assert libc.pwrite(fd, mapped.address, PAGE-64, 19) == PAGE-64
    expected = bytearray(snapshot)
    expected[19:PAGE-45] = snapshot[:PAGE-64]
    assert mapped.read() == os.pread(fd, 8*PAGE, 0) == expected
    a10.punch(fd, PAGE+7, 31)
    assert mapped.read()[PAGE:PAGE+40] == b'Z'*7 + b'\0'*31 + b'Z'*2
    os.ftruncate(fd, PAGE+57)
    a11.sigbus(fd, 2*PAGE)
    os.ftruncate(fd, 8*PAGE)
    assert os.pread(fd, PAGE-57, PAGE+57) == b'\0'*(PAGE-57)
    mapped.close()
    os.close(fd)
    emit('BOUNDARIES', dict(concurrent_disjoint_writes=64, short_copy=32,
                           partial_hole=True, truncate=True, eof_sigbus=True,
                           efault_unchanged=True, overlapping_source=True))


def main():
    params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
    work = Path('/host') / params['idax.run']
    control = os.open('/dev/idax-control', os.O_RDWR)
    view = create(control, wait_file(work / 'table1.json'))
    if params.get('idax.restore') == '1':
        root = Path('/run/restored')
        root.mkdir()
        run('mount', '-t', 'ext4', '-o', 'ro,noload,dax=always', f'/dev/idax{view}', str(root))
        fd = os.open(root / 'dir/payload', os.O_RDONLY)
        mapped = Mapping(fd, 8 * PAGE)
        expected = bytearray(a10.EXPECTED)
        expected[PAGE:2*PAGE] = b'C' * PAGE
        expected[2*PAGE+37:2*PAGE+44] = b'partial'
        assert mapped.read() == os.pread(fd, 8*PAGE, 0) == expected
        emit('RESTORED', dict(producer_exited=True, bytes=8*PAGE))
        wait_file(work / 'done.json')
        mapped.close()
        os.close(fd)
        run('umount', str(root))
        destroy(control, view)
        os.close(control)
        return
    a10.attach(control, view, '/dev/vdb')
    capacity = int(params.get('idax.resident', '8192'))
    ioctl(control, 14, Resident(view, 0, capacity), False)
    attach(control, view, wait_file(work / 'pool1.json'))
    root = a10.mount(f'/dev/idax{view}', 'seal')
    fd = os.open(root / 'dir/payload', os.O_RDWR)
    original = os.pread(fd, 8 * PAGE, 0)
    expected = bytearray(original)
    mapped, alias = a11.Shared(fd, 8 * PAGE), a11.Shared(fd, 8 * PAGE)
    private = Mapping(fd, 8 * PAGE, private=True)
    C.memmove(private.address + 11, b'anon', 4)
    parent, child_connection = mp.Pipe()
    child_process = mp.Process(target=fork_reader, args=(alias, private, child_connection))
    child_process.daemon = True
    child_process.start()
    def fork_check(preserved=None):
        parent.send((bytes(expected), preserved))
        assert parent.poll(30), 'forked reader did not reply'
        return parent.recv()
    children = []
    class Touch(C.Structure):
        _fields_ = [('sum', C.c_uint64), ('minor', C.c_uint64), ('major', C.c_uint64)]
    touch = C.CDLL('/host/build/seal-probe.so').seal_touch
    touch.argtypes = (C.c_void_p, C.c_size_t, C.POINTER(Touch))
    touch.restype = None
    probe = Touch()
    touch(mapped.address, 8*PAGE, C.byref(probe))
    mapping_checks = params.get('idax.mapping') == '1'
    lazy_parameter = Path('/sys/module/idax/parameters/lazy_mmap')
    lazy_mmap = lazy_parameter.exists() and lazy_parameter.read_text().strip() in ('Y', '1')
    from write_ranges import RangeWrites
    ranges_test = RangeWrites(root, a11.Shared, Mapping) if mapping_checks else None
    fail_pool = Path('/sys/module/pool/parameters/pool_fail_pid')
    if mapping_checks and ('kasan' in os.uname().release or 'kcsan' in os.uname().release):
        assert fail_pool.exists(), 'missing pool allocation failure injector'
    if mapping_checks and fail_pool.exists():
        assert mapped.read() == alias.read() == expected
        pfns = [alias.pfn(i) for i in range(8)]
        fail_pool.write_text(str(os.getpid()))
        expect_error(lambda: os.pwrite(fd, b'!', 19), {errno.ENOMEM})
        assert fail_pool.read_text().strip() == '0'
        assert [alias.pfn(i) for i in range(8)] == pfns
        assert mapped.read() == alias.read() == os.pread(fd, 8*PAGE, 0) == expected
        emit('ALLOCATION', dict(failure='ENOMEM', original_source_preserved=True))
    fail_track = Path('/sys/module/handoff/parameters/track_fail_after')
    if mapping_checks and fail_track.exists():
        fail_track.write_text('0')
        try:
            assert os.pwrite(fd, original[:PAGE], 0) == PAGE
        finally:
            fail_track.write_text('-1')
        assert mapped.read() == alias.read() == os.pread(fd, 8*PAGE, 0) == expected
        fork_check()
        emit('REGISTRATION', dict(written_bytes=PAGE, aliases_refaulted=True))
    if mapping_checks:
        libc = C.CDLL(None, use_errno=True)
        libc.madvise.argtypes = (C.c_void_p, C.c_size_t, C.c_int)
        libc.pwrite.argtypes = (C.c_int, C.c_void_p, C.c_size_t, C.c_longlong)
        libc.pwrite.restype = C.c_ssize_t
        assert libc.madvise(mapped.address+3*PAGE, PAGE, 4) == 0
        assert libc.pwrite(fd, mapped.address+3*PAGE, PAGE, 3*PAGE) == PAGE
        assert mapped.read() == alias.read() == expected
        emit('SOURCE_FAULT', dict(shared_source=True, same_file=True))
    if params.get('idax.pool_prepare') == '1':
        from pool_prepare import check
        emit('POOL_PREPARE', check(control, view, wait_file(work/'pool1.json'), fd))
    for generation in (2, 3):
        if mapping_checks:
            assert mapped.read() == alias.read() == expected
            fork_check()
            start_pfns = [alias.pfn(i) for i in range(8)]
        value = bytes([generation + 64]) * PAGE
        mapped.write(PAGE, value)
        expected[PAGE:2*PAGE] = value
        if mapping_checks:
            # Inspect PTEs before reading data can hide a dropped mapping.
            after_mmap = [alias.pfn(i) for i in range(8)]
            assert all(after_mmap[i] == start_pfns[i] for i in range(8) if i != 1)
            q = mapped.pfn(1)
            assert after_mmap[1] == q
            assert os.pwrite(fd, value, PAGE) == PAGE
            assert [alias.pfn(i) for i in range(8)] == after_mmap
            assert mapped.pfn(1) == q
        assert os.pwrite(fd, b'partial', 2*PAGE + 37) == 7
        expected[2*PAGE + 37:2*PAGE + 44] = b'partial'
        if mapping_checks:
            after_pwrite = present_pfns(alias)
            assert all(after_pwrite[i] == after_mmap[i] for i in range(8) if i != 2)
            if lazy_mmap:
                assert after_pwrite[2] is None and present_pfns(mapped)[2] is None
                assert C.string_at(mapped.address + 2*PAGE, PAGE) == expected[2*PAGE:3*PAGE]
                assert C.string_at(alias.address + 2*PAGE, PAGE) == expected[2*PAGE:3*PAGE]
                after_pwrite = [alias.pfn(i) for i in range(8)]
            assert after_pwrite[2] == mapped.pfn(2)
            assert after_pwrite[2] != after_mmap[2]
            assert os.pwrite(fd, b'partial', 2*PAGE + 37) == 7
            assert [alias.pfn(i) for i in range(8)] == after_pwrite
            # Stage an overlapping mmap source before updating Q.
            libc_write = C.CDLL(None, use_errno=True).pwrite
            libc_write.argtypes = (C.c_int, C.c_void_p, C.c_size_t, C.c_longlong)
            libc_write.restype = C.c_ssize_t
            assert libc_write(fd, mapped.address + PAGE, PAGE, PAGE) == PAGE
            assert [alias.pfn(i) for i in range(8)] == after_pwrite
            fork_check()
        assert mapped.read() == alias.read() == os.pread(fd, 8*PAGE, 0) == expected
        os.fsync(fd)
        before = [mapped.pfn(i) for i in range(8)]
        aliases = [alias.pfn(i) for i in range(8)]
        class Iovec(C.Structure):
            _fields_ = [('base', C.c_void_p), ('length', C.c_size_t)]
        libc = C.CDLL(None, use_errno=True)
        libc.vmsplice.argtypes = (C.c_int, C.POINTER(Iovec), C.c_size_t, C.c_uint)
        libc.vmsplice.restype = C.c_ssize_t
        pipe = os.pipe()
        iov = Iovec(mapped.address + PAGE, PAGE)
        pinned = libc.vmsplice(pipe[1], C.byref(iov), 1, 0)
        assert pinned == PAGE, (pinned, C.get_errno())
        expect_error(lambda: command(control, 24, view, generation, fd=fd), {errno.EBUSY})
        assert os.read(pipe[0], PAGE) == value
        os.close(pipe[0]); os.close(pipe[1])
        emit('PIN', dict(generation=generation, bytes=pinned, prepare_rejected=True))
        # Cancel keeps the current page and permits a later write fault.
        command(control, 24, view, generation, fd=fd)
        command(control, 11, view, generation)
        assert [mapped.pfn(i) for i in range(8)] == before
        mapped.write(PAGE, value)
        os.fsync(fd)
        assert mapped.read() == alias.read() == expected
        before = [mapped.pfn(i) for i in range(8)]
        aliases = [alias.pfn(i) for i in range(8)]
        fork_pfns = fork_check()
        start = time.perf_counter_ns()
        prep = command(control, 24, view, generation, fd=fd)
        emit('PREPARED', dict(generation=generation, count=prep.count))
        frame = wait_file(work / f'reserved-{generation}.json')
        class Range(C.Structure):
            _fields_ = [('extent', Extent), ('physical', C.c_uint64)]
        ranges = (Range * len(frame['ranges']))(*[Range(Extent(*r[:5]), r[5]) for r in frame['ranges']])
        ranges[-1].extent.generation += 1
        expect_error(lambda: command(control, 20, view, generation, entries=C.addressof(ranges),
                    count=len(ranges), scanned_inodes=frame['revision'], sealed_layer=frame['layer']), {errno.EINVAL})
        ranges[-1].extent.generation -= 1
        command(control, 20, view, generation, entries=C.addressof(ranges), count=len(ranges),
                scanned_inodes=frame['revision'], sealed_layer=frame['layer'])
        command(control, 7, view, generation)
        expect_error(lambda: command(control, 11, view, generation), {errno.EPERM})
        emit('DETACHED', generation)
        delta = wait_file(work / f'install-{generation}.json')
        fresh = os.open('/dev/vdb', os.O_RDWR)
        command(control, 21, view, generation, fd=fresh, count=prep.count,
                scanned_inodes=frame['revision'], sealed_layer=delta['sealed_layer'])
        os.close(fresh)
        attach(control, view, delta['next_pool'])
        command(control, 10, view, generation)
        pause_ms = (time.perf_counter_ns() - start) / 1e6
        # Read pagemap before any application data access after sealing.
        after = [mapped.pfn(i) for i in range(8)]
        assert after == before, (before, after)
        assert [alias.pfn(i) for i in range(8)] == aliases
        assert fork_check(fork_pfns) == before
        touch(mapped.address, 8*PAGE, C.byref(probe))
        minor, major = probe.minor, probe.major
        assert minor == major == 0, (minor, major)
        assert mapped.read() == alias.read() == os.pread(fd, 8*PAGE, 0) == expected
        newer = Mapping(fd, 8*PAGE)
        assert newer.read() == expected
        assert [newer.pfn(i) for i in range(8)] == before
        assert [mapped.pfn(i) for i in range(8)] == before
        assert [alias.pfn(i) for i in range(8)] == aliases
        assert private.read()[11:15] == b'anon'
        newer.close()
        child = create(control, wait_file(work / f'child-{generation}.json'))
        target = Path(f'/run/sealed-{generation}')
        target.mkdir()
        run('mount', '-t', 'ext4', '-o', 'ro,noload,dax=always', f'/dev/idax{child}', str(target))
        childfd = os.open(target / 'dir/payload', os.O_RDONLY)
        snapshot = Mapping(childfd, 8*PAGE)
        assert snapshot.read() == expected
        assert snapshot.pfn(1) == before[1]
        children.append((child, target, childfd, snapshot, bytes(expected)))
        # Q publication changes the current view; every snapshot retains P.
        mapped.write(PAGE + 19, b'next')
        expected[PAGE+19:PAGE+23] = b'next'
        assert alias.read() == os.pread(fd, 8*PAGE, 0) == expected
        assert mapped.pfn(1) != before[1]
        fork_check()
        for _, _, _, snapshot, frozen in children:
            assert snapshot.read() == frozen
        emit('FINISHED', dict(generation=generation, present_pages=8, preserved_pfns=8,
                             alias_pages=8, pause_ms=pause_ms, minor_faults=minor,
                             major_faults=major, before=before, after=after,
                             mapped_cow=mapping_checks, repeated_q=mapping_checks, lazy_mmap=lazy_mmap))
        wait_file(work / f'finished-{generation}.json')
        if generation == 2 and ranges_test:
            if params.get('idax.pool_prepare') == '1':
                emit('RANGE_PREPARE', ranges_test.prepare(control, view, delta['next_pool']))
            emit('RANGE_WRITES', ranges_test.run())
    if ranges_test:
        ranges_test.close()
    parent.send(None)
    child_process.join(30)
    assert child_process.exitcode == 0
    for child, target, childfd, snapshot, _ in children:
        snapshot.close()
        os.close(childfd)
        run('umount', str(target))
        destroy(control, child)
    private.close()
    alias.close()
    mapped.close()
    os.close(fd)
    if mapping_checks:
        mapped_boundaries(root)
        if capacity <= 1024:
            from write_ranges import pressure_writes
            emit('WRITE_PRESSURE', pressure_writes(root, capacity, control, view))
    a10.random_io(root)
    if params.get('idax.stress') == '1' or params.get('idax.core_stress') == '1':
        seeds = (17017,) if params.get('idax.core_stress') == '1' else (321, 1024, 2026, 4096, 17017)
        workers = 4 if params.get('idax.core_stress') == '1' else 8
        for seed in seeds:
            subprocess.run(['/opt/xfstests/ltp/fsx', '-N', '20000', '-S', str(seed),
                            str(root / f'fsx-{seed}')], check=True, timeout=300)
        stress = root / 'fsstress'
        stress.mkdir()
        subprocess.run(['/opt/xfstests/ltp/fsstress', '-d', str(stress), '-n', '4000',
                        '-p', str(workers), '-s', '17017'], check=True, timeout=600)
        emit('STRESS', dict(fsx_seeds=len(seeds), fsx_operations=20000*len(seeds),
                            fsstress_workers=workers, fsstress_operations=4000*workers))
    run('umount', str(root))
    run('e2fsck', '-fn', f'/dev/idax{view}')
    destroy(control, view)
    os.close(control)
    emit('DRAINED', {})
    wait_file(work / 'done.json')


if __name__ == '__main__':
    main()
