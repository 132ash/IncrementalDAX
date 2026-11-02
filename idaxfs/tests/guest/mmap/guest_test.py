#!/usr/bin/env python3
"""Hybrid PTE coherence and lifetime tests on real ext4 mounts."""
import ctypes as C
import importlib.util
import json
import mmap
import multiprocessing as mp
import os
from pathlib import Path
import signal
import subprocess
import sys

spec = importlib.util.spec_from_file_location('a10_helpers', '/host/tests/guest/private/guest_test.py')
a10 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a10)
from guest_test import (PAGE, LIBC, Mapping, create, destroy, run, snapshot, wait_file)


class Shared(Mapping):
    def __init__(self, fd, length):
        self.length = length
        self.address = LIBC.mmap(None, length, 3, mmap.MAP_SHARED, fd, 0)
        if self.address == C.c_void_p(-1).value:
            raise OSError(C.get_errno(), 'mmap')

    def write(self, offset, data):
        C.memmove(self.address + offset, data, len(data))


def race_writer(fd, lane, barrier):
    mapped = Shared(fd, 8 * PAGE)
    barrier.wait()
    for turn in range(32):
        # Disjoint bytes in one page: whole-page COW must preserve both writers.
        byte = bytes([lane * 64 + turn])
        if lane:
            mapped.write(2 * PAGE + 128, byte * 32)
        else:
            assert os.pwrite(fd, byte * 32, 2 * PAGE + 32) == 32
    mapped.close()


def truncate_race(fd, barrier):
    mapped = Shared(fd, 8 * PAGE)
    barrier.wait()
    for turn in range(32):
        # Page zero remains valid while the tail is repeatedly removed.
        mapped.write(17, bytes([turn]))
        assert C.string_at(mapped.address + 17, 1) == bytes([turn])
    mapped.close()


def sigbus(fd, offset):
    pid = os.fork()
    if pid == 0:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        mapped = Mapping(fd, 8 * PAGE)
        C.string_at(mapped.address + offset, 1)
        os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGBUS, status


def filesystem_stress(root):
    """Exercise upstream syscall combinations on the actual hybrid mount."""
    for seed in (321, 1024, 2026):
        print(f'A11_FSX seed={seed}', flush=True)
        subprocess.run(['/opt/xfstests/ltp/fsx', '-N', '2000', '-S', str(seed),
                        str(root / f'fsx-{seed}')], check=True, timeout=120)
    stress = root / 'fsstress'
    stress.mkdir()
    print('A11_FSSTRESS', flush=True)
    subprocess.run(['/opt/xfstests/ltp/fsstress', '-d', str(stress), '-n', '500',
                    '-p', '4', '-s', '321'], check=True, timeout=120)


def main():
    params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
    work = Path('/host') / params['idax.run']
    fixture = json.loads((work / 'fixture.json').read_text())
    table = wait_file(work / 'table1.json')
    if table.get('stress_reference'):
        root = a10.mount('/dev/vdd', 'a11-reference', reference=True)
        filesystem_stress(root)
        run('umount', str(root))
        run('e2fsck', '-fn', '/dev/vdd')
        print('A11_REPORT', json.dumps({'block_reference': True, 'e2fsck_clean': True}), flush=True)
        return
    control = os.open('/dev/idax-control', os.O_RDWR)
    views = [create(control, table) for _ in range(2)]
    for view, device in zip(views, ('/dev/vdb', '/dev/vdc')):
        a10.attach(control, view, device)
    roots = [a10.mount(f'/dev/idax{v}', f'a11-{v}') for v in views]
    fds = [os.open(p / 'dir/payload', os.O_RDWR) for p in roots]
    fa, fb = fds
    a, b = views
    ino = os.fstat(fa).st_ino
    trace = Path('/trace')
    (trace / 'current_tracer').write_text('function')
    (trace / 'set_ftrace_filter').write_text('dax_hybrid_fault\ndax_iomap_rw\nidax_private_page\n')
    (trace / 'tracing_on').write_text('1')
    ma, mb = Shared(fa, 8 * PAGE), Shared(fb, 8 * PAGE)
    ro = Mapping(fa, 8 * PAGE)
    anon = Mapping(fa, 8 * PAGE, private=True)
    expected = bytearray(a10.EXPECTED)
    assert ma.read() == mb.read() == ro.read() == anon.read() == expected
    assert ma.pfn(1) == mb.pfn(1) == ro.pfn(1)
    original_pfn = ma.pfn(1)
    C.memmove(anon.address + PAGE + 7, b'anonymous', 9)
    assert os.pread(fa, 9, PAGE + 7) == b'C' * 9
    before = a10.status(control, a)
    ma.write(PAGE + 37, b'm' * 31)
    expected[PAGE + 37:PAGE + 68] = b'm' * 31
    assert ma.read() == ro.read() == os.pread(fa, 8 * PAGE, 0) == expected
    assert mb.read() == a10.EXPECTED and ma.pfn(1) != original_pfn
    assert ma.pfn(1) == ro.pfn(1)
    assert anon.read()[PAGE + 7:PAGE + 16] == b'anonymous'
    pages = [a10.status(control, a, p * PAGE) for p in fixture['blocks']]
    assert [p['state'] for p in pages] == [0, 1, 0, 0, 0, 0, 0, 0]
    assert pages[1]['cow_bytes'] - before['cow_bytes'] == PAGE
    # fsync, then dirty the existing writable PTE again, then msync.
    os.fsync(fa)
    ma.write(PAGE + 37, b'n' * 31)
    expected[PAGE + 37:PAGE + 68] = b'n' * 31
    LIBC.msync.argtypes = [C.c_void_p, C.c_size_t, C.c_int]
    assert LIBC.msync(ma.address, ma.length, 4) == 0
    print('A11_FLUSH', json.dumps({'upper_offset': pages[1]['upper_offset'],
                                 'bytes': PAGE}), flush=True)
    wait_file(work / 'host-checked.json')
    # write() must revoke an already faulted shared DAX PTE.
    assert os.pwrite(fa, b'write', 7 * PAGE + 9) == 5
    expected[7 * PAGE + 9:7 * PAGE + 14] = b'write'
    assert ma.read() == ro.read() == expected
    # A source mmap of this same inode must not deadlock under invalidation.
    assert LIBC.pwrite(fa, ma.address + 7 * PAGE, 64, 6 * PAGE) == 64
    expected[6 * PAGE:6 * PAGE + 64] = expected[7 * PAGE:7 * PAGE + 64]
    assert ma.read() == expected
    # Anonymous COW made from an already-private file page is independent too.
    private2 = Mapping(fa, 8 * PAGE, private=True)
    C.memmove(private2.address + PAGE, b'local', 5)
    assert os.pread(fa, 5, PAGE) == b'C' * 5
    # Fork shares file mappings, anonymous copies remain process-private.
    barrier = mp.Barrier(3)
    children = [mp.Process(target=race_writer, args=(fa, lane, barrier)) for lane in (0, 1)]
    for child in children:
        child.start()
    barrier.wait()
    for child in children:
        child.join(30)
        assert child.exitcode == 0, child.exitcode
    assert os.pread(fa, 32, 2 * PAGE + 32) == bytes([31]) * 32
    assert os.pread(fa, 32, 2 * PAGE + 128) == bytes([95]) * 32
    assert ma.read() == ro.read() == os.pread(fa, 8 * PAGE, 0)
    # Full/partial punch revokes private and shared PTEs; anon COW survives.
    a10.punch(fa, PAGE + 1, PAGE - 1)
    a10.punch(fa, 3 * PAGE, PAGE)
    assert ma.read()[PAGE + 1:2 * PAGE] == b'\0' * (PAGE - 1)
    assert ma.read()[3 * PAGE:4 * PAGE] == b'\0' * PAGE
    assert anon.read()[PAGE + 7:PAGE + 16] == b'anonymous'
    assert private2.read()[PAGE:PAGE + 5] == b'local'
    # Writable fault of a hole must allocate and initialize a complete page.
    ma.write(3 * PAGE + 15, b'hole')
    assert os.pread(fa, PAGE, 3 * PAGE) == b'\0' * 15 + b'hole' + b'\0' * (PAGE - 19)
    barrier = mp.Barrier(2)
    child = mp.Process(target=truncate_race, args=(fa, barrier))
    child.start()
    barrier.wait()
    for _ in range(24):
        os.ftruncate(fa, PAGE + 57)
        os.ftruncate(fa, 8 * PAGE)
    child.join(30)
    assert child.exitcode == 0
    assert ma.read()[PAGE + 57:] == b'\0' * (7 * PAGE - 57)
    os.ftruncate(fa, PAGE + 57)
    sigbus(fa, 2 * PAGE)
    # Partial last page is zero past EOF, and extension cannot expose old bytes.
    assert C.string_at(ma.address + PAGE + 57, PAGE - 57) == b'\0' * (PAGE - 57)
    os.ftruncate(fa, 8 * PAGE)
    assert ma.read()[PAGE + 57:] == b'\0' * (7 * PAGE - 57)
    assert mb.read() == a10.EXPECTED
    assert os.fstat(fa).st_ino == ino
    observed = snapshot(control, a, fa, fixture['blocks'][0] * PAGE)
    assert observed['data_folios'] == 0 and observed['dax_calls'] > 0
    os.fsync(fa)
    # Unlink with fd/VMA live must keep both readable and writable.
    os.unlink(roots[0] / 'hardlink')
    os.unlink(roots[0] / 'dir/payload')
    ma.write(21, b'open')
    assert os.pread(fa, 4, 21) == b'open'
    os.fsync(fa)
    for mapped in (ma, ro, anon, private2):
        mapped.close()
    os.close(fa)
    filesystem_stress(roots[0])
    run('umount', str(roots[0]))
    run('e2fsck', '-fn', f'/dev/idax{a}')
    destroy(control, a)
    assert mb.read() == a10.EXPECTED
    mb.close()
    os.close(fb)
    run('umount', str(roots[1]))
    destroy(control, b)
    (trace / 'tracing_on').write_text('0')
    text = (trace / 'trace').read_text()
    paths = {n: text.count(n + ' <-') for n in ('dax_hybrid_fault', 'dax_iomap_rw', 'idax_private_page')}
    assert all(paths.values()), paths
    print('A11_REPORT', json.dumps({'trace_calls': paths, 'initial_data_states': [p['state'] for p in pages],
          'data_folios': observed['data_folios'], 'race_writes': 64, 'truncate_cycles': 24,
          'same_inode': True, 'peer_survived': True, 'anonymous_cow_preserved': True,
          'fsx_seeds': [321, 1024, 2026], 'fsx_operations_per_seed': 2000,
          'fsstress_workers': 4, 'fsstress_operations_per_worker': 500,
          'e2fsck_clean': True}), flush=True)
    os.close(control)


if __name__ == '__main__':
    main()
