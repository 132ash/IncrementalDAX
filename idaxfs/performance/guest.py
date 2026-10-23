#!/usr/bin/env python3
"""Single-threaded, quiescent ext4 workload with timed checkpoint ioctls."""
import ctypes as C
import importlib.util
import json
import os
from pathlib import Path
import random
import sys
import time

sys.path.insert(0, '/host/steps/A9')
spec = importlib.util.spec_from_file_location('a12', '/host/steps/A12/guest_test.py')
a12 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a12)
a10, a11 = a12.a10, a12.a11
from guest_test import PAGE, Extent, create, destroy, wait_file, run


def timed(f):
    start = time.perf_counter_ns()
    result = f()
    return result, (time.perf_counter_ns() - start) / 1e6


def main():
    params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
    work = Path('/host') / params['idax.run']
    config = wait_file(work / 'config.json')
    control = os.open('/dev/idax-control', os.O_RDWR)
    view = create(control, wait_file(work / 'table1.json'))
    a10.attach(control, view, '/dev/vdb')
    root = a10.mount(f'/dev/idax{view}', 'performance')
    fd = os.open(root / 'bench', os.O_RDWR)
    size = os.fstat(fd).st_size
    mapping = a11.Shared(fd, size)
    expected = bytearray(b'Q' * size)
    assert mapping.read() == expected
    for round_number in range(config['rounds']):
        generation = round_number + 2
        if config['pattern'] == 'scattered':
            pages = random.Random(1701 + round_number).sample(range(size // PAGE), config['pages'])
        else:
            start = (round_number * 13) % (size // PAGE - config['pages'] + 1)
            pages = range(start, start + config['pages'])
        def write():
            for page in pages:
                value = bytes([65 + round_number % 26]) * PAGE
                mapping.write(page * PAGE, value)
                expected[page * PAGE:(page + 1) * PAGE] = value
        _, write_ms = timed(write)
        if round_number == 0 and config.get('abort_once'):
            a12.command(control, 6, view, generation, fd=fd)
            a12.command(control, 11, view, generation)
            # Abort must restore normal mmap dirty tracking. Redirty a page
            # that was already flushed during the abandoned checkpoint.
            first = next(iter(pages))
            mapping.write(first * PAGE, b'R' * PAGE)
            expected[first * PAGE:(first + 1) * PAGE] = b'R' * PAGE
            assert mapping.read() == expected
        before = a10.status(control, view)
        pause_start = time.perf_counter_ns()
        prep, prepare_ms = timed(lambda: a12.command(control, 6, view, generation, fd=fd))
        after = a10.status(control, view)
        changes = (a12.Change * prep.count)()
        _, dump_ms = timed(lambda: a12.command(control, 8, view, generation,
                           entries=C.addressof(changes), count=len(changes)))
        print('PERF_PREPARED', json.dumps(dict(generation=generation,
              changes=[dict(logical=e.logical, offset=e.offset) for e in changes])), flush=True)
        wait_file(work / f'reserved-{generation}.json')
        _, detach_ms = timed(lambda: a12.command(control, 7, view, generation))
        print('PERF_DETACHED', generation, flush=True)
        delta = wait_file(work / f'install-{generation}.json')
        entries = (Extent * len(delta['extents']))(*[Extent(**e) for e in delta['extents']])
        fresh = os.open('/dev/vdb', os.O_RDWR)
        _, install_ms = timed(lambda: a12.command(control, 9, view, generation,
                            fd=fresh, entries=C.addressof(entries), count=len(entries),
                            sealed_layer=delta['sealed_layer']))
        os.close(fresh)
        _, thaw_ms = timed(lambda: a12.command(control, 10, view, generation))
        pause_wall_ms = (time.perf_counter_ns() - pause_start) / 1e6
        contents, refault_ms = timed(mapping.read)
        assert contents == expected
        _, warm_read_ms = timed(mapping.read)
        assert os.pread(fd, size, 0) == expected
        print('PERF_FINISHED', json.dumps(dict(generation=generation, dirty_pages=prep.count,
              scanned_inodes=prep.scanned_inodes, write_ms=write_ms,
              prepare_ms=prepare_ms, dump_ms=dump_ms, detach_ms=detach_ms,
              install_ms=install_ms, thaw_ms=thaw_ms, pause_wall_ms=pause_wall_ms,
              refault_ms=refault_ms, warm_read_ms=warm_read_ms,
              checkpoint_write_bytes=after['write_bytes'] - before['write_bytes'],
              checkpoint_flushes=after['flushes'] - before['flushes'])), flush=True)
        wait_file(work / f'finished-{generation}.json')
    mapping.close()
    os.close(fd)
    run('umount', str(root))
    run('e2fsck', '-fn', f'/dev/idax{view}')
    destroy(control, view)
    os.close(control)
    print('PERF_DRAINED', flush=True)
    wait_file(work / 'done.json')
    print('PERF_GUEST_PASS', flush=True)


if __name__ == '__main__':
    main()
