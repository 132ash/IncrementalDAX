"""Identical runtime workload and dirty pages; checkpoint differs by filesystem."""
import ctypes as C
import fcntl
import json
import os
import struct
import resource
from writeback import snapshot as writeback_snapshot
from continuous import Trajectory
from application import Application
from pathlib import Path
import subprocess
import sys
import time
from control_channel import guest_channel

channel = None

sys.path.insert(0, '/host/benchmarks')
import guest_api as perf
# This file is __main__; import resolves the existing benchmarks/guest.py.
a12, a10, a11 = perf.a12, perf.a10, perf.a11
from guest_test import PAGE, Extent, create, destroy, wait_file, run, snapshot, ioctl


def emit(marker, value):
    if channel:
        channel.send('CMP_' + marker, value)
    else:
        print('CMP_' + marker, json.dumps(value), flush=True)


def main():
    global channel
    channel = guest_channel()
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

    application = Application(root, config['application_root']) if config.get('application_root') else None
    trajectory = None
    if config.get('trajectory', 'none') != 'none':
        trajectory = Trajectory(root, config['trajectory'], control, view if dax else None, emit)
        trajectory.touch()
        trajectory.run(config['warmup_seconds'], 1)
        trajectory.verify()
    for r in range(config['rounds']):
        generation = r + 2
        app_before = writeback_snapshot(control, view) if application and resident else None
        app_round = application.run(r + 1) if application else None
        if app_round is not None:
            app_round['writeback_before'] = app_before
            app_round['writeback_after'] = writeback_snapshot(control, view) if resident else None
        if trajectory:
            seconds = 8 if config['trajectory'] == 'burst' and r == 0 else config['epoch_seconds']
            trajectory.run(seconds, generation)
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
        wb_before = writeback_snapshot(control, view) if resident else None
        protocol_before = channel.wait_ns
        start = time.perf_counter_ns()
        if dax:
            before = a10.status(control, view)
            prep, prepare_ms = perf.timed(lambda: a12.command(control, 6, view, generation, fd=fd))
            after = a10.status(control, view)
            wb_prepared = writeback_snapshot(control, view) if resident else None
            changes = (a12.Change * prep.count)()
            _, dump_ms = perf.timed(lambda: a12.command(control, 8, view, generation,
                                entries=C.addressof(changes), count=len(changes)))
            emit('PREPARED', dict(generation=generation, changes=[dict(logical=e.logical, offset=e.offset) for e in changes]))
            channel.receive(f'reserved-{generation}.json')
            _, detach_ms = perf.timed(lambda: a12.command(control, 7, view, generation))
            emit('DETACHED', generation)
            delta = channel.receive(f'install-{generation}.json')
            receipts_ms = 0
            if resident:
                receipts = channel.receive(f'receipts-{generation}.json')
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
            # Optional bounded EPT warmup; accounted inside application pause.
            warm_count = min(config.get('warm_pages', 0), config['pages'])
            _, warmup_ms = perf.timed(lambda: touch_pages(mapping.address + first * PAGE, warm_count * PAGE))
            _, thaw_ms = perf.timed(lambda: a12.command(control, 10, view, generation))
            extra = dict(writeback_before=wb_before, writeback_prepared=wb_prepared, warmup_pages=warm_count, warmup_ms=warmup_ms, receipts_ms=receipts_ms, handoff=handoff, private_pages_before=before['private_pages'],
                cow_bytes=before['cow_bytes'], write_bytes_before=before['write_bytes'],
                registered_offsets=prep.scanned_inodes, dump_ms=dump_ms, detach_ms=detach_ms, install_ms=install_ms,
                dirty_pages=prep.count, checkpoint_write_bytes=after['write_bytes'] - before['write_bytes'])
        else:
            _, prepare_ms = perf.timed(lambda: fcntl.ioctl(mountfd, 0xc0045877, 0))
            emit('PREPARED', dict(generation=generation))
            channel.receive(f'install-{generation}.json')
            _, thaw_ms = perf.timed(lambda: fcntl.ioctl(mountfd, 0xc0045878, 0))
            extra = {}
        pause_wall_ms = (time.perf_counter_ns() - start) / 1e6
        # Separate faults from copying a whole Python bytes object.
        def touch():
            return touch_pages(mapping.address, size)
        faults_before = resource.getrusage(resource.RUSAGE_SELF)
        checksum, refault_ms = perf.timed(touch)
        faults_after = resource.getrusage(resource.RUSAGE_SELF)
        assert checksum == sum(expected[::PAGE])
        _, warm_touch_ms = perf.timed(touch)
        assert mapping.read() == expected and os.pread(fd, size, 0) == expected
        if trajectory:
            _, first_ms = perf.timed(trajectory.touch)
            _, second_ms = perf.timed(trajectory.touch)
            _, hot_ms = perf.timed(lambda: trajectory.touch(True))
            extra['trajectory'] = dict(active_seconds=trajectory.active_seconds, elapsed_active_seconds=trajectory.elapsed_seconds,
                application_write_bytes=trajectory.bytes(), first_touch_ms=first_ms,
                second_touch_ms=second_ms, hot_touch_ms=hot_ms,
                pause_plus_first_ms=pause_wall_ms + first_ms,
                full_pages=config['dataset_mib'] * 256, hot_pages=8192)
            trajectory.verify()
            extra['trajectory']['expected_hot_sha256'] = trajectory.hashes()
        emit('FINISHED', dict(application=app_round, generation=generation, write_ms=write_ms, fsync_ms=fsync_ms, prepare_ms=prepare_ms,
            thaw_ms=thaw_ms, pause_wall_ms=pause_wall_ms, refault_ms=refault_ms,
            warm_touch_ms=warm_touch_ms,
            guest_minor_faults=faults_after.ru_minflt - faults_before.ru_minflt,
            guest_major_faults=faults_after.ru_majflt - faults_before.ru_majflt, pause_plus_first_ms=pause_wall_ms + refault_ms,
            protocol_wait_ms=(channel.wait_ns - protocol_before) / 1e6, **extra))
        channel.receive(f'finished-{generation}.json')
    if trajectory:
        if config['trajectory'] == 'burst':
            trajectory.run(2, config['rounds'] + 2)
        trajectory.verify()
        emit('TRACE_DONE', dict(active_seconds=trajectory.active_seconds, elapsed_active_seconds=trajectory.elapsed_seconds,
            application_write_bytes=trajectory.bytes()))
        trajectory.close()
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
    channel.receive('done.json')
    channel.close()


if __name__ == '__main__':
    main()
