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
    ioctl(control, 14, Resident(view, 0, 8192), False)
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
    for generation in (2, 3):
        value = bytes([generation + 64]) * PAGE
        mapped.write(PAGE, value)
        expected[PAGE:2*PAGE] = value
        assert os.pwrite(fd, b'partial', 2*PAGE + 37) == 7
        expected[2*PAGE + 37:2*PAGE + 44] = b'partial'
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
                             major_faults=major, before=before, after=after))
        wait_file(work / f'finished-{generation}.json')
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
    a10.random_io(root)
    if params.get('idax.stress') == '1':
        for seed in (321, 1024, 2026, 4096, 17017):
            subprocess.run(['/opt/xfstests/ltp/fsx', '-N', '20000', '-S', str(seed),
                            str(root / f'fsx-{seed}')], check=True, timeout=300)
        stress = root / 'fsstress'
        stress.mkdir()
        subprocess.run(['/opt/xfstests/ltp/fsstress', '-d', str(stress), '-n', '4000',
                        '-p', '8', '-s', '17017'], check=True, timeout=600)
        emit('STRESS', dict(fsx_seeds=5, fsx_operations=100000, fsstress_workers=8,
                            fsstress_operations=32000))
    run('umount', str(root))
    run('e2fsck', '-fn', f'/dev/idax{view}')
    destroy(control, view)
    os.close(control)
    emit('DRAINED', {})
    wait_file(work / 'done.json')


if __name__ == '__main__':
    main()
