#!/usr/bin/env python3
"""Pending source pages, out-of-order readiness, and late-COW rejection."""
import ctypes as C
import errno
import importlib.util
import json
import os
from pathlib import Path
import signal

spec = importlib.util.spec_from_file_location('a11_helpers', '/host/tests/guest/mmap/guest_test.py')
a11 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a11)
a10 = a11.a10
from guest_test import PAGE, LIBC, Extent, Mapping, create, destroy, ioctl, run, wait_file, expect_error, snapshot


class Ready(C.Structure):
    _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32),
                ('view_generation', C.c_uint64), ('token', C.c_uint64), ('extent', Extent)]


def publish(control, view, message, **overrides):
    message = dict(message, **overrides)
    extent = Extent(**{name: message[name] for name, _ in Extent._fields_})
    ioctl(control, 13, Ready(view, 0, message['view_generation'], message['token'], extent), False)


def pending_fault(fd):
    pid = os.fork()
    if pid == 0:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        mapping = Mapping(fd, 8 * PAGE)
        C.string_at(mapping.address + 2 * PAGE, 1)
        os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGBUS


def checkpoint(control, view, fd, work, mapping, expected, block, late):
    spec = importlib.util.spec_from_file_location('a12_control', '/host/tests/guest/checkpoint/guest_test.py')
    a12 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(a12)
    wait_file(work / 'checkpoint-go.json')
    # This controller is the only remaining accessor to the parent mount;
    # its application accesses stop across the synchronous handshake.
    prep = a12.command(control, 6, view, 2, fd=fd)
    changes = (a12.Change * prep.count)()
    a12.command(control, 8, view, 2, entries=C.addressof(changes), count=len(changes))
    print('A13_CHECKPOINT_PREPARED', json.dumps([dict(logical=e.logical, offset=e.offset) for e in changes]), flush=True)
    wait_file(work / 'checkpoint-reserved.json')
    a12.command(control, 7, view, 2)
    print('A13_CHECKPOINT_DETACHED', flush=True)
    delta = wait_file(work / 'checkpoint-install.json')
    entries = (Extent * len(delta['extents']))(*[Extent(**e) for e in delta['extents']])
    fresh = os.open('/dev/vdb', os.O_RDWR)
    a12.command(control, 9, view, 2, fd=fresh, entries=C.addressof(entries),
                count=len(entries), sealed_layer=delta['sealed_layer'])
    os.close(fresh)
    a12.command(control, 10, view, 2)
    assert mapping.read() == os.pread(fd, 8 * PAGE, 0) == expected
    assert a10.status(control, view, block * PAGE)['state'] == 0
    # Same old completion now fails the view generation check after seal.
    expect_error(lambda: publish(control, view, late), {errno.ESTALE})
    print('A13_CHECKPOINT_FINISHED', flush=True)


def main():
    params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
    work = Path('/host') / params['idax.run']
    peer = params.get('idax.peer') == '1'
    name = 'peer' if peer else 'main'
    control = os.open('/dev/idax-control', os.O_RDWR)
    table = wait_file(work / f'table-{name}.json')
    blocks = json.loads((work / 'fixture.json').read_text())['blocks']
    view = create(control, table)
    if not peer:
        a10.attach(control, view, '/dev/vdb')
    root = a10.mount(f'/dev/idax{view}', 'a13', readonly=peer)
    fd = os.open(root / 'dir/payload', os.O_RDONLY if peer else os.O_RDWR)
    mapping = Mapping(fd, 8 * PAGE)
    assert os.pread(fd, PAGE, 0) == b'A' * PAGE
    expect_error(lambda: os.pread(fd, PAGE, 2 * PAGE), {errno.EAGAIN})
    pending_fault(fd)
    local = None
    if not peer:
        local_view = create(control, table)
        local_root = a10.mount(f'/dev/idax{local_view}', 'a13-local', readonly=True)
        local_fd = os.open(local_root / 'dir/payload', os.O_RDONLY)
        local_map = Mapping(local_fd, 8 * PAGE)
        local = (local_view, local_root, local_fd, local_map)
        before = a10.status(control, view)
        # A full-page overwrite can become PRIVATE without waiting for old bytes.
        assert os.pwrite(fd, b'W' * PAGE, 2 * PAGE) == PAGE
        status = a10.status(control, view, blocks[2] * PAGE)
        assert status['state'] == 1 and status['cow_bytes'] == before['cow_bytes']
    print('A13_PENDING', name, flush=True)
    # Page 6 completes while page 2's HTTP read is deliberately blocked.
    fast = wait_file(work / f'fast-{name}.json')
    expect_error(lambda: publish(control, view, fast, view_generation=99), {errno.ESTALE})
    expect_error(lambda: publish(control, view, fast, token=99), {errno.ESTALE})
    publish(control, view, fast)
    publish(control, view, fast)
    expect_error(lambda: publish(control, view, fast, token=99), {errno.ESTALE})
    if local:
        publish(control, local[0], fast)
        assert C.string_at(local[3].address + 6 * PAGE, PAGE) == b'S' * PAGE
    assert os.pread(fd, PAGE, 6 * PAGE) == b'S' * PAGE
    assert C.string_at(mapping.address + 6 * PAGE, PAGE) == b'S' * PAGE
    print('A13_FAST', name, flush=True)
    slow = wait_file(work / f'slow-{name}.json')
    if peer:
        publish(control, view, slow)
    else:
        expect_error(lambda: publish(control, view, slow), {errno.ESTALE})
        assert a10.status(control, view, blocks[2] * PAGE)['state'] == 1
        publish(control, local[0], slow)
        assert local[3].read()[2 * PAGE:3 * PAGE] == b'R' * PAGE
    expected = bytearray(a10.EXPECTED)
    expected[2 * PAGE:3 * PAGE] = (b'R' if peer else b'W') * PAGE
    expected[6 * PAGE:7 * PAGE] = b'S' * PAGE
    assert mapping.read() == os.pread(fd, 8 * PAGE, 0) == expected
    before_pfn = mapping.pfn(6)
    if local:
        assert before_pfn == local[3].pfn(6)
    observed = snapshot(control, view, fd, blocks[6] * PAGE)
    assert observed['data_folios'] == 0 and observed['dax_calls'] > 0
    print('A13_READY', name, flush=True)
    wait_file(work / 'pressure-done.json')
    assert mapping.read() == expected and mapping.pfn(6) == before_pfn
    if local:
        local[3].close()
        os.close(local[2])
        run('umount', str(local[1]))
        destroy(control, local[0])
        print('A13_LOCAL_RELEASED', flush=True)
        checkpoint(control, view, fd, work, mapping, expected, blocks[2], slow)
    else:
        wait_file(work / 'main-unbound.json')
        assert mapping.read() == expected
        print('A13_PEER_SURVIVED_UNBIND', flush=True)
    wait_file(work / 'finish.json')
    if not peer:
        os.fsync(fd)
    mapping.close()
    os.close(fd)
    run('umount', str(root))
    destroy(control, view)
    print('A13_REPORT', json.dumps({'vm': name, 'missing_read_eagain': True,
          'missing_fault_sigbus': True, 'late_cow_preserved': not peer,
          'refault_same_pfn': True, 'data_folios': 0}), flush=True)
    os.close(control)


if __name__ == '__main__':
    main()
