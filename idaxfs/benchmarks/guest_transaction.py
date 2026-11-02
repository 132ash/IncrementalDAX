"""Identical runtime workload and dirty pages; checkpoint differs by filesystem."""
import ctypes as C
import fcntl
import json
import os
import struct
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, '/host/benchmarks')
import guest_api as perf
# This file is __main__; import resolves the existing benchmarks/guest.py.
a12, a10, a11 = perf.a12, perf.a10, perf.a11
from guest_test import PAGE, Extent, create, destroy, wait_file, run, snapshot, ioctl


def emit(marker, value):
    print('CMP_' + marker, json.dumps(value), flush=True)


def main():
    params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
    work = Path('/host') / params['idax.run']
    config = wait_file(work / 'config.json')
    dax = config['system'] != 'overlaybd'
    resident = config['system'] == 'a14'
    control = os.open('/dev/idax-control', os.O_RDWR) if dax else None
    if dax:
        view = create(control, wait_file(work / 'table1.json'))
        a10.attach(control, view, '/dev/vdb')
        if resident:
            class Resident(C.Structure):
                _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('capacity', C.c_uint64)]
            ioctl(control, 14, Resident(view, 0, 8192), False)
        device = f'/dev/idax{view}'
    else:
        device = '/dev/vdb'
    root = a10.mount(device, 'compare', reference=not dax)
    if config['access']:
        block_before = [int(v) for v in Path('/sys/block/vdb/stat').read_text().split()]
        result = subprocess.run(['/host/build/comparison-access', str(root / 'bench')],
                                check=True, text=True, capture_output=True)
        emit('ACCESS', [json.loads(line) for line in result.stdout.splitlines()])
        block_after = [int(v) for v in Path('/sys/block/vdb/stat').read_text().split()]
        emit('ACCESS_IO', dict(reads=block_after[0] - block_before[0],
                              read_bytes=(block_after[2] - block_before[2]) * 512))
    fd = os.open(root / 'bench', os.O_RDWR)
    size = os.fstat(fd).st_size
    mapping = a11.Shared(fd, size)
    touch_pages = C.CDLL('/host/build/comparison-touch.so').touch_pages
    touch_pages.argtypes = (C.c_void_p, C.c_size_t)
    touch_pages.restype = C.c_uint64
    expected = bytearray(b'Q' * size)
    assert mapping.read() == expected
    mountfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    def pagemap():
        with open('/proc/self/pagemap', 'rb', buffering=0) as f:
            f.seek(mapping.address // PAGE * 8)
            return list(struct.unpack(f'{size // PAGE}Q', f.read(size // PAGE * 8)))

    for r in range(config['rounds']):
        generation = r + 2
        first = (r * 13) % (size // PAGE - config['pages'] + 1)
        def write():
            for p in range(first, first + config['pages']):
                value = bytes([65 + r % 26]) * PAGE
                mapping.write(p * PAGE, value)
                expected[p * PAGE:(p + 1) * PAGE] = value
        _, write_ms = perf.timed(write)
        fsync_ms = 0
        if config.get('presync'):
            _, fsync_ms = perf.timed(lambda: os.fsync(fd))
        # Diagnostics are outside the reported checkpoint operation time.
        previous_ptes = pagemap() if resident else []
        start = time.perf_counter_ns()
        if dax:
            before = a10.status(control, view)
            prep, prepare_ms = perf.timed(lambda: a12.command(control, 6, view, generation, fd=fd))
            after = a10.status(control, view)
            changes = (a12.Change * prep.count)()
            _, dump_ms = perf.timed(lambda: a12.command(control, 8, view, generation,
                                entries=C.addressof(changes), count=len(changes)))
            emit('PREPARED', dict(generation=generation, changes=[dict(logical=e.logical, offset=e.offset) for e in changes]))
            wait_file(work / f'reserved-{generation}.json')
            _, detach_ms = perf.timed(lambda: a12.command(control, 7, view, generation))
            emit('DETACHED', generation)
            delta = wait_file(work / f'install-{generation}.json')
            receipts_ms = 0
            if resident:
                receipts = wait_file(work / f'receipts-{generation}.json')
                positions = (a12.Change * len(receipts))(*[a12.Change(e['logical'], e['offset'] if e['offset'] is not None else 2**64-1) for e in receipts])
                _, receipts_ms = perf.timed(lambda: a12.command(control, 15, view, generation,
                    entries=C.addressof(positions), count=len(positions)))
            entries = (Extent * len(delta['extents']))(*[Extent(**e) for e in delta['extents']])
            fresh = os.open('/dev/vdb', os.O_RDWR)
            _, install_ms = perf.timed(lambda: a12.command(control, 9, view, generation, fd=fresh,
                entries=C.addressof(entries), count=len(entries), sealed_layer=delta['sealed_layer']))
            os.close(fresh)
            handoff = {}
            if resident:
                new_ptes = pagemap()
                present = sum(e >> 63 for e in new_ptes)
                unchanged = [p for p in range(size // PAGE) if not first <= p < first + config['pages']]
                assert present == size // PAGE, 'INSTALL left previously mapped pages absent'
                assert all(previous_ptes[p] == new_ptes[p] for p in unchanged), 'unchanged shared PTE changed'
                mask = (1 << 55) - 1
                assert all((previous_ptes[p] & mask) != (new_ptes[p] & mask) for p in range(first, first + config['pages']))
                remaining = a10.status(control, view)['private_pages']
                assert remaining == 0
                handoff = dict(present_before_resume=present, unchanged_ptes=len(unchanged),
                    changed_pfns=config['pages'], private_pages_after_install=remaining)
            _, thaw_ms = perf.timed(lambda: a12.command(control, 10, view, generation))
            extra = dict(receipts_ms=receipts_ms, handoff=handoff, private_pages_before=before['private_pages'],
                cow_bytes=before['cow_bytes'], write_bytes_before=before['write_bytes'],
                registered_offsets=prep.scanned_inodes, dump_ms=dump_ms, detach_ms=detach_ms, install_ms=install_ms,
                dirty_pages=prep.count, checkpoint_write_bytes=after['write_bytes'] - before['write_bytes'])
        else:
            _, prepare_ms = perf.timed(lambda: fcntl.ioctl(mountfd, 0xc0045877, 0))
            emit('PREPARED', dict(generation=generation))
            wait_file(work / f'install-{generation}.json')
            _, thaw_ms = perf.timed(lambda: fcntl.ioctl(mountfd, 0xc0045878, 0))
            extra = {}
        pause_wall_ms = (time.perf_counter_ns() - start) / 1e6
        # Separate faults from copying a whole Python bytes object.
        def touch():
            return touch_pages(mapping.address, size)
        checksum, refault_ms = perf.timed(touch)
        assert checksum == sum(expected[::PAGE])
        _, warm_touch_ms = perf.timed(touch)
        assert mapping.read() == expected and os.pread(fd, size, 0) == expected
        emit('FINISHED', dict(generation=generation, write_ms=write_ms, fsync_ms=fsync_ms, prepare_ms=prepare_ms,
            thaw_ms=thaw_ms, pause_wall_ms=pause_wall_ms, refault_ms=refault_ms,
            warm_touch_ms=warm_touch_ms, **extra))
        wait_file(work / f'finished-{generation}.json')
    mapping.close()
    if config.get('writes'):
        result = subprocess.run(['/host/build/p04-write-access', str(root / 'bench')],
            check=True, text=True, capture_output=True)
        emit('WRITES', [json.loads(line) for line in result.stdout.splitlines()])
    os.close(mountfd)
    os.close(fd)
    run('umount', str(root))
    run('e2fsck', '-fn', device)
    if dax:
        destroy(control, view)
        os.close(control)
    emit('DRAINED', {})
    wait_file(work / 'done.json')


if __name__ == '__main__':
    main()
