#!/usr/bin/env python3
"""Pause a live application across two in-place checkpoint publications."""
import ctypes as C
import errno
import importlib.util
import json
import multiprocessing as mp
import os
from pathlib import Path
import signal
import struct

spec = importlib.util.spec_from_file_location('a11_helpers', '/host/tests/guest/mmap/guest_test.py')
a11 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a11)
a10 = a11.a10
from guest_test import PAGE, LIBC, Mapping, Extent, create, destroy, ioctl, run, snapshot, wait_file, expect_error


class Checkpoint(C.Structure):
    _fields_ = [('id', C.c_uint32), ('fd', C.c_int32), ('generation', C.c_uint64),
                ('entries', C.c_uint64), ('count', C.c_uint32), ('state', C.c_uint32),
                ('scanned_inodes', C.c_uint64), ('sealed_layer', C.c_uint64)]


class Change(C.Structure):
    _fields_ = [('logical', C.c_uint64), ('offset', C.c_uint64)]


class Resident(C.Structure):
    _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('capacity', C.c_uint64)]


legacy_attach = a10.attach

def resident_attach(control, view, path):
    legacy_attach(control, view, path)
    ioctl(control, 14, Resident(view, 0, 8192), False)

a10.attach = resident_attach


def command(control, number, view, generation, **kw):
    return ioctl(control, number, Checkpoint(id=view, generation=generation, **kw))


def alias_reader(mapped, private, connection):
    LIBC.mprotect.argtypes = [C.c_void_p, C.c_size_t, C.c_int]
    assert LIBC.mprotect(mapped.address, mapped.length, 1) == 0
    for _ in range(2):
        expected = connection.recv()
        assert mapped.read() == expected
        old = mapped.pfn(1)
        connection.send('present')
        assert connection.recv() == 'installed'
        assert mapped.pfn(1) != old  # check before faulting through a read
        assert mapped.read() == expected
        assert private.read()[PAGE + 7:PAGE + 16] == b'anonymous'
        connection.send('verified')


def check_read_runs(fd, expected):
    # Batched reads must stop at private pages and source overrides, preserve
    # unaligned boundaries, and copy correctly across multiple iov segments.
    for offset, length in ((1, 8 * PAGE), (PAGE - 17, 3 * PAGE + 47),
                           (2 * PAGE - 7, 4 * PAGE + 19),
                           (len(expected) - 37, 2 * PAGE)):
        assert os.pread(fd, length, offset) == expected[offset:offset + length]
    buffers = [bytearray(37), bytearray(PAGE + 19), bytearray(2 * PAGE + 5)]
    length = sum(map(len, buffers))
    assert os.preadv(fd, buffers, PAGE - 13) == length
    assert b''.join(buffers) == expected[PAGE - 13:PAGE - 13 + length]


def application(root, connection, work, control, view, logical):
    fd = os.open(root / 'dir/payload', os.O_RDWR)
    mapped = a11.Shared(fd, 8 * PAGE)
    private = Mapping(fd, 8 * PAGE, private=True)
    assert mapped.read() == a10.EXPECTED
    C.memmove(private.address + PAGE + 7, b'anonymous', 9)
    orphan = os.open(root / 'orphan', os.O_CREAT | os.O_RDWR, 0o600)
    os.write(orphan, b'orphan-live')
    os.unlink(root / 'orphan')
    ino = os.fstat(fd).st_ino
    untouched_pfn = mapped.pfn(0)
    lazy = Mapping(fd, 8 * PAGE)
    def lazy_present():
        with open('/proc/self/pagemap', 'rb', buffering=0) as entries:
            entries.seek((lazy.address // PAGE + 1) * 8)
            return struct.unpack('Q', entries.read(8))[0] >> 63
    assert not lazy_present()
    zero = os.open(root / 'zero-page', os.O_CREAT | os.O_RDWR, 0o600)
    os.write(zero, b'x' * PAGE)
    os.pwrite(zero, b'\0' * PAGE, 0)
    os.fsync(zero)
    mapped.write(PAGE + 37, b'W' * 31)
    os.sync()
    # A clean resident mmap page must not be written again by fsync.
    print('A14_MMAP_CLEAN_READY', logical, flush=True)
    wait_file(work / 'clean-check.json')
    for _ in range(3):
        os.fsync(fd)
    stable_pfn = mapped.pfn(1)
    print('A14_MMAP_READY', logical, flush=True)
    wait_file(work / 'writeback-armed.json')
    mapped.write(PAGE + 37, b'A' * 31)
    wait_file(work / 'writeback-held.json')
    # Old write has reached storage but its completion is held at the relay.
    mapped.write(PAGE + 37, b'B' * 31)
    assert mapped.pfn(1) == stable_pfn
    print('A14_MMAP_REDIRTY', flush=True)
    os.fsync(fd)
    print('A14_MMAP_STABLE', flush=True)
    wait_file(work / 'writeback-verified.json')
    parent_alias, child_alias = mp.Pipe()
    alias = mp.Process(target=alias_reader, args=(mapped, private, child_alias))
    alias.start()
    expected = bytearray(a10.EXPECTED)
    for generation, byte in ((2, b'1'), (3, b'2')):
        mapped.write(PAGE + 37, b'A' * 31)
        expected[PAGE + 37:PAGE + 68] = byte * 31
        # Two fsyncs on the same private mapping must keep its RAM page alive.
        private_pfn = mapped.pfn(1)
        os.fsync(fd)
        assert mapped.pfn(1) == private_pfn
        mapped.write(PAGE + 37, byte * 31)
        os.fsync(fd)
        assert mapped.pfn(1) == private_pfn
        check_read_runs(fd, expected)
        os.pwrite(orphan, byte, 0)
        parent_alias.send(bytes(expected))
        assert parent_alias.poll(15) and parent_alias.recv() == 'present'
        connection.send({'generation': generation, 'pid': os.getpid()})
        os.kill(os.getpid(), signal.SIGSTOP)
        assert os.fstat(fd).st_ino == ino
        assert mapped.pfn(0) == untouched_pfn
        assert not lazy_present()
        assert os.pread(zero, PAGE, 0) == b'\0' * PAGE
        assert mapped.pfn(1) != private_pfn  # present before any application read
        assert mapped.read() == os.pread(fd, 8 * PAGE, 0) == expected
        check_read_runs(fd, expected)
        assert private.read()[PAGE + 7:PAGE + 16] == b'anonymous'
        assert os.pread(orphan, 11, 0) == byte + b'rphan-live'
        parent_alias.send('installed')
        assert parent_alias.poll(15) and parent_alias.recv() == 'verified'
        connection.send({'resumed': generation})
        assert connection.recv() == 'next'
    alias.join(15)
    assert alias.exitcode == 0
    print('A14_READ_RUNS_PASS', flush=True)
    lazy.close()
    os.close(zero)
    mapped.close()
    private.close()
    os.close(orphan)
    os.close(fd)


def restore(table):
    control = os.open('/dev/idax-control', os.O_RDWR)
    view = create(control, table)
    a10.attach(control, view, '/dev/vdb')
    root = a10.mount(f'/dev/idax{view}', 'a14-restored')
    fd = os.open(root / 'dir/payload', os.O_RDONLY)
    mapped = Mapping(fd, 8 * PAGE)
    expected = bytearray(a10.EXPECTED)
    expected[PAGE + 37:PAGE + 68] = b'2' * 31
    assert mapped.read() == os.pread(fd, 8 * PAGE, 0) == expected
    assert not (root / 'orphan').exists()
    mapped.close()
    os.close(fd)
    run('umount', str(root))
    run('e2fsck', '-fn', f'/dev/idax{view}')
    destroy(control, view)
    os.close(control)
    print('A14_RESTORED', flush=True)


def main():
    params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
    if params.get('idax.reference') == '1':
        root = a10.mount('/dev/vdb', 'a14-independent', reference=True)
        expected = bytearray(a10.EXPECTED)
        expected[PAGE + 37:PAGE + 68] = b'2' * 31
        assert (root / 'dir/payload').read_bytes() == expected
        assert not (root / 'orphan').exists()
        run('umount', str(root))
        run('e2fsck', '-fn', '/dev/vdb')
        print('A14_REFERENCE_PASS', flush=True)
        return
    work = Path('/host') / params['idax.run']
    if params.get('idax.recovery') == 'reference':
        root = a10.mount('/dev/vdb', 'a14-crash-reference', reference=True)
        assert (root / 'crash-durable').read_bytes() == b'R' * (3 * PAGE)
        run('umount', str(root))
        run('e2fsck', '-fn', '/dev/vdb')
        print('A14_CRASH_REFERENCE_PASS', flush=True)
        return
    table = wait_file(work / 'table1.json')
    if params.get('idax.recovery') in ('write', 'read'):
        control = os.open('/dev/idax-control', os.O_RDWR)
        view = create(control, table)
        a10.attach(control, view, '/dev/vdb')
        root = a10.mount(f'/dev/idax{view}', 'a14-crash')
        if params['idax.recovery'] == 'write':
            durable_fd = os.open(root / 'crash-durable', os.O_CREAT | os.O_RDWR, 0o600)
            os.write(durable_fd, b'R' * (3 * PAGE))
            os.fsync(durable_fd)
            a10.fsync_dir(root)
            print('A14_CRASH_DURABLE', flush=True)
            wait_file(work / 'never-resume.json')  # host kills this VM
        assert (root / 'crash-durable').read_bytes() == b'R' * (3 * PAGE)
        run('umount', str(root))
        run('e2fsck', '-fn', f'/dev/idax{view}')
        destroy(control, view)
        os.close(control)
        print('A14_CRASH_RECOVERED', flush=True)
        return
    if params.get('idax.sharing') == '1':
        config = wait_file(work / 'config.json')
        control = os.open('/dev/idax-control', os.O_RDWR)
        view = create(control, table)
        a10.attach(control, view, '/dev/vdb')
        root = a10.mount(f'/dev/idax{view}', 'a14-sharing')
        fd = os.open(root / 'dir/payload', os.O_RDWR)
        mapped = a11.Shared(fd, 8 * PAGE)
        expected = bytearray(a10.EXPECTED)
        expected[PAGE + 37:PAGE + 68] = (b'1' if config['generation'] == 2 else b'2') * 31
        assert mapped.read() == expected
        print('A14_SHARE_READY', json.dumps({'gfns': [mapped.pfn(i) for i in range(8)]}), flush=True)
        wait_file(work / 'cow.json')
        byte = bytes([65 + config['child']])
        mapped.write(PAGE + 37, byte * 31)
        expected[PAGE + 37:PAGE + 68] = byte * 31
        os.fsync(fd)
        assert mapped.read() == expected
        print('A14_SHARE_COW', json.dumps({'gfns': [mapped.pfn(i) for i in range(8)], 'value': byte[0]}), flush=True)
        wait_file(work / 'done.json')
        mapped.close()
        os.close(fd)
        run('umount', str(root))
        run('e2fsck', '-fn', f'/dev/idax{view}')
        destroy(control, view)
        os.close(control)
        return
    if (work / 'restore.json').exists():
        restore(table)
        return
    blocks = json.loads((work / 'fixture.json').read_text())['blocks']
    control = os.open('/dev/idax-control', os.O_RDWR)
    view = create(control, table)
    a10.attach(control, view, '/dev/vdb')
    root = a10.mount(f'/dev/idax{view}', 'a14-parent')
    fd = os.open(root / 'dir/payload', os.O_RDONLY)
    peer = create(control, table)
    peer_root = a10.mount(f'/dev/idax{peer}', 'a14-old', readonly=True)
    peer_fd = os.open(peer_root / 'dir/payload', os.O_RDONLY)
    peer_map = Mapping(peer_fd, 8 * PAGE)
    assert peer_map.read() == a10.EXPECTED
    parent, app = mp.Pipe()
    child = mp.Process(target=application, args=(root, app, work, control, view, blocks[1] * PAGE))
    child.start()
    children = []
    reports = []
    for generation in (2, 3):
        assert parent.poll(60), 'application did not reach checkpoint'
        ready = parent.recv()
        assert ready['generation'] == generation
        _, stopped = os.waitpid(child.pid, os.WUNTRACED)
        assert os.WIFSTOPPED(stopped)
        prep = command(control, 6, view, generation, fd=fd)
        assert prep.state == 1 and prep.count > 0
        assert command(control, 6, view, generation, fd=fd).count == prep.count
        if generation == 2:
            # Before detach, a resource reservation failure can safely abort.
            assert command(control, 11, view, generation).state == 0
            prep = command(control, 6, view, generation, fd=fd)
        changes = (Change * prep.count)()
        command(control, 8, view, generation, entries=C.addressof(changes), count=len(changes))
        print('A14_PREPARED', json.dumps({'generation': generation,
              'changes': [dict(logical=e.logical, offset=e.offset) for e in changes],
              'scanned_inodes': prep.scanned_inodes}), flush=True)
        wait_file(work / f'reserved-{generation}.json')
        assert command(control, 7, view, generation).state == 2
        assert command(control, 7, view, generation).state == 2
        expect_error(lambda: command(control, 11, view, generation), {errno.EPERM})
        expect_error(lambda: os.pread(fd, PAGE, 0), {errno.EBUSY})
        expect_error(lambda: os.fsync(fd), {errno.EBUSY})
        print('A14_DETACHED', generation, flush=True)
        receipts = wait_file(work / f'receipts-{generation}.json')
        positions = (Change * len(receipts))(*[Change(e['logical'], e['offset'] if e['offset'] is not None else 2**64-1) for e in receipts])
        command(control, 15, view, generation, entries=C.addressof(positions), count=len(positions))
        delta = wait_file(work / f'install-{generation}.json')
        entries = (Extent * len(delta['extents']))(*[Extent(**e) for e in delta['extents']])
        fresh = os.open('/dev/vdb', os.O_RDWR)
        args = dict(fd=fresh, entries=C.addressof(entries), count=len(entries), sealed_layer=delta['sealed_layer'])
        expect_error(lambda: command(control, 9, view, generation - 1, **args), {errno.ESTALE})
        old_generation = entries[0].generation
        entries[0].generation += 999
        expect_error(lambda: command(control, 9, view, generation, **args), {errno.ESTALE})
        entries[0].generation = old_generation
        # A late validation failure must undo earlier holds and reservations.
        checked = next(i for i, e in enumerate(receipts) if e['offset'] is not None)
        old_offset = entries[checked].offset
        entries[checked].offset += PAGE
        expect_error(lambda: command(control, 9, view, generation, **args), {errno.ERANGE})
        entries[checked].offset = old_offset
        bad_fd = dict(args, fd=-1)
        expect_error(lambda: command(control, 9, view, generation, **bad_fd), {errno.EBADF})
        assert command(control, 12, view, generation).state == 2
        inject = Path('/sys/module/handoff/parameters/restore_fail_after')
        if inject.exists():
            inject.write_text('1')
            expect_error(lambda: command(control, 9, view, generation, **args), {errno.EINTR})
            assert command(control, 12, view, generation).state == 4
            expect_error(lambda: command(control, 10, view, generation), {errno.EPERM})
            expect_error(lambda: command(control, 11, view, generation), {errno.EPERM})
            expect_error(lambda: os.pread(fd, PAGE, 0), {errno.EBUSY})
            print('A14_INSTALL_RETRY', generation, flush=True)
        assert command(control, 9, view, generation, **args).state == 3
        assert command(control, 9, view, generation, **args).state == 3
        assert a10.status(control, view)['private_pages'] == 0
        os.close(fresh)
        assert command(control, 10, view, generation).state == 0
        assert command(control, 10, view, generation).state == 0
        assert a10.status(control, view, blocks[1] * PAGE)['state'] == 0
        os.kill(child.pid, signal.SIGCONT)
        assert parent.poll(30), 'application did not resume'
        assert parent.recv() == {'resumed': generation}
        print('A14_INSTALLED', generation, flush=True)
        # Fresh child mounts use a separate upper so orphan recovery cannot
        # alter the frozen view or the parent's still-open unlinked inode.
        child_table = wait_file(work / f'child-{generation}.json')
        cv = create(control, child_table)
        a10.attach(control, cv, f'/dev/vd{chr(ord("c") + generation - 2)}')
        cr = a10.mount(f'/dev/idax{cv}', f'a14-child-{generation}')
        cf = os.open(cr / 'dir/payload', os.O_RDONLY)
        cm = Mapping(cf, 8 * PAGE)
        byte = b'1' if generation == 2 else b'2'
        expected = bytearray(a10.EXPECTED)
        expected[PAGE + 37:PAGE + 68] = byte * 31
        assert cm.read() == expected and not (cr / 'orphan').exists()
        parent_map = Mapping(fd, 8 * PAGE)
        assert parent_map.read() == expected and parent_map.pfn(1) == cm.pfn(1)
        parent_map.close()
        assert peer_map.read() == a10.EXPECTED
        if children:
            assert children[0][3].read()[PAGE + 37:PAGE + 68] == b'1' * 31
        children.append((cv, cr, cf, cm))
        observed = snapshot(control, view, fd, blocks[1] * PAGE)
        assert observed['data_folios'] == 0 and observed['pfn'] == cm.pfn(1)
        reports.append({'generation': generation, 'private_pages_sealed': len(changes),
                        'scanned_inodes': prep.scanned_inodes, 'shared_pfn': observed['pfn']})
        print('A14_FINISHED', generation, flush=True)
        wait_file(work / f'finished-{generation}.json')
        parent.send('next')
    child.join(20)
    assert child.exitcode == 0
    os.close(fd)
    a10.random_io(root)
    if params.get('idax.stress') == '1':
        a11.filesystem_stress(root)
    for cv, cr, cf, cm in children:
        cm.close()
        os.close(cf)
        run('umount', str(cr))
        run('e2fsck', '-fn', f'/dev/idax{cv}')
        destroy(control, cv)
    peer_map.close()
    os.close(peer_fd)
    run('umount', str(peer_root))
    destroy(control, peer)
    run('umount', str(root))
    run('e2fsck', '-fn', f'/dev/idax{view}')
    destroy(control, view)
    print('A14_REPORT', json.dumps({'checkpoints': reports, 'fd_vma_survived': True,
          'fork_readonly_aliases': True,
          'anonymous_cow_preserved': True, 'orphan_parent_live_children_clean': True}), flush=True)
    os.close(control)


if __name__ == '__main__':
    main()
