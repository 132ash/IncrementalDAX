"""Identical runtime workload and dirty pages; checkpoint differs by filesystem."""
import ctypes as C
import fcntl
import json
import os
from pathlib import Path
import resource
import struct
import subprocess
import sys
import time

sys.path.insert(0, '/host/benchmarks/support')
sys.path.insert(0, '/host/linux/qemu')
from writeback import snapshot as writeback_snapshot
from continuous import Trajectory
from application import Application
import page_state
from control_channel import guest_channel

channel = None

from memory_members import MemberIndex, BLOCK
import guest_api as perf
# This file is __main__; import resolves the existing benchmarks/guest/guest.py.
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
    cpu = config.get('write_diagnostics', {}).get('guest_cpu', config.get('guest_main_cpu', 0))
    if cpu >= 0:
        os.sched_setaffinity(0, {cpu})
    dax = config['system'] != 'overlaybd'
    resident = config['system'] == 'a14'
    control = os.open('/dev/idax-control', os.O_RDWR) if dax else None
    inplace = resident and config.get('inplace_seal', False)
    memory = config.get('completion_mode') == 'memory'
    def attach_pool(binding):
        class Pool(C.Structure):
            _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32),
                        ('binding', C.c_uint64), ('generation', C.c_uint64)]
        ioctl(control, 25, Pool(view, 0, binding['index'], binding['generation']), False)
    if dax:
        view = create(control, wait_file(work / 'table1.json'))
        a10.attach(control, view, '/dev/vdb')
        if resident:
            class Resident(C.Structure):
                _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('capacity', C.c_uint64)]
            ioctl(control, 14, Resident(view, 0, min(config['mib'], 1024) * 256), False)
            if inplace:
                attach_pool(wait_file(work / 'pool1.json'))
        device = f'/dev/idax{view}'
    else:
        device = '/dev/vdb'
    install_handoff = None
    if resident and config.get('compact_handoff'):
        install_handoff = C.CDLL('/host/build/checkpoint-handoff.so').idax_handoff
        install_handoff.argtypes = [C.c_int, C.c_uint32, C.c_int, C.c_uint64,
                            C.c_char_p, C.c_size_t, C.POINTER(C.c_double)]
        install_handoff.restype = C.c_int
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
        return page_state.read([(mapping.address, size)])

    fast = resident and config.get('async_checkpoint', False)
    def stage_ranges(frame, generation):
        if not frame['pages']: return None
        class Range(C.Structure):
            _fields_ = [('extent', Extent), ('physical', C.c_uint64)]
        entries = (Range * len(frame['ranges']))(*[Range(Extent(*e[:5]), e[5]) for e in frame['ranges']])
        return a12.command(control, 20, view, generation, entries=C.addressof(entries),
                           count=len(entries), scanned_inodes=frame['revision'], sealed_layer=frame['layer'])

    runtime_stages = {}
    member_indexes = {}
    def memory_description(generation, frozen=False):
        class Block(C.Structure):
            _fields_ = [('logical', C.c_uint64), ('members', C.c_uint64), ('dirty', C.c_uint64)]
        length = config['mib'] << 20
        blocks = (Block * ((length + BLOCK - 1) // BLOCK))()
        result = a12.command(control, 31 if frozen else 30, view, generation,
                             entries=C.addressof(blocks), count=len(blocks))
        index = member_indexes.setdefault(generation, MemberIndex(generation, length))
        return index.observe(((p.logical, p.members, p.dirty) for p in blocks[:result.count]),
                             result.scanned_inodes, frozen=frozen)

    def memory_prepare(generation):
        started = time.perf_counter_ns()
        description = memory_description(generation)
        emit('MEMORY_STAGE', description)
        frame = channel.receive(f'memory-stage-{generation}.json')
        stage_ranges(frame, generation)
        stats = runtime_stages.setdefault(generation, dict(calls=0, elapsed_ms=0, added_pages=0))
        stats['calls'] += 1
        stats['elapsed_ms'] += (time.perf_counter_ns()-started)/1e6
        stats['added_pages'] += sum(r[2]//PAGE for r in frame['ranges'])
    def prepare_ranges(generation, mode='runtime'):
        started, cpu = time.perf_counter_ns(), time.thread_time_ns()
        emit('STAGE', dict(generation=generation, mode=mode))
        frame = channel.receive(f'stage-{generation}.json')
        stage_ranges(frame, generation)
        elapsed = (time.perf_counter_ns() - started) / 1e6
        consumed = (time.thread_time_ns() - cpu) / 1e6
        pages = sum(row[2] // PAGE for row in frame['ranges'])
        emit('STAGED', dict(generation=generation, mode=mode,
            revision=frame['revision'], pages=frame['pages'], added_pages=pages,
            elapsed_ms=elapsed, cpu_ms=consumed))
        if mode == 'runtime':
            stats = runtime_stages.setdefault(generation, dict(calls=0, elapsed_ms=0, cpu_ms=0, added_pages=0))
            stats['calls'] += 1
            stats['elapsed_ms'] += elapsed
            stats['cpu_ms'] += consumed
            stats['added_pages'] += pages
        return elapsed

    def runtime_prepare(generation):
        return (lambda: prepare_ranges(generation)) if fast and config.get('runtime_stage', True) else None

    application = Application(root, config['application_root']) if config.get('application_root') else None
    trajectory = None
    if config.get('trajectory', 'none') != 'none':
        trajectory = Trajectory(root, config['trajectory'], control, view if dax else None, emit)
        trajectory.touch()
        trajectory.run(config['warmup_seconds'], 1, runtime_prepare(2))
        trajectory.verify()
    cow_page = None
    for r in range(config['rounds']):
        generation = r + 2
        app_before = writeback_snapshot(control, view) if application and resident else None
        app_round = application.run(r + 1) if application else None
        if app_round is not None:
            app_round['writeback_before'] = app_before
            app_round['writeback_after'] = writeback_snapshot(control, view) if resident else None
        if trajectory:
            seconds = 8 if config['trajectory'] == 'burst' and r == 0 else config['epoch_seconds']
            trajectory.run(seconds, generation, runtime_prepare(generation))
        scenario = ('small-prepared' if r < 3 else 'large-prepared' if r < 6 else 'large-immediate') if config.get('scenarios') else 'custom'
        pages = (64 if r < 3 else config['bench_pages']) if config.get('scenarios') else config['pages']
        presync = (r < 6) if config.get('scenarios') else config.get('presync')
        first = (r * 13) % (size // PAGE - pages + 1)
        def write():
            batch = config.get('write_diagnostics', {}).get('write_bytes', PAGE) // PAGE
            for p in range(first, first + pages, batch):
                length = min(batch, first + pages - p) * PAGE
                value = bytes([65 + r % 26]) * length
                if config.get('write_api', 'mmap') == 'pwrite':
                    assert os.pwrite(fd, value, p * PAGE) == length
                else:
                    mapping.write(p * PAGE, value)
                expected[p * PAGE:p * PAGE + length] = value
                if memory and not (p - first + length // PAGE) % 16384:
                    memory_prepare(generation)
        diagnostic = None
        if config.get('write_diagnostics'):
            from write_diagnostics import WriteDiagnostic
            diagnostic = WriteDiagnostic(work, config['write_diagnostics'], fd, mapping, size, dax, channel,
                                         control, view if dax else None)
            diagnostic.prepare()
        round_start = time.perf_counter_ns()
        if config.get('write_workload'):
            import importlib.util
            options = config['write_workload']
            spec = importlib.util.spec_from_file_location('write_workload', options['module'])
            workload = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workload)
            write_diagnostic = workload.run(work, options, fd, mapping, size, dax,
                channel, control, view if dax else None, generation)
            write_ms = write_diagnostic['write_ms']
            write_end = time.perf_counter_ns()
            write_diagnostic['preparation_to_write_end_ms'] = (
                write_end - write_diagnostic.pop('preparation_started_ns')) / 1e6
        else:
            _, write_ms = perf.timed(write)
            write_end = time.perf_counter_ns()
            write_diagnostic = diagnostic.finish(generation, write_ms) if diagnostic else None
        if diagnostic and config['write_diagnostics']['variant'].endswith('unmapped'):
            mapping = a11.Shared(fd, size)
            assert mapping.read() == expected
        fsync_ms = 0
        if presync:
            _, fsync_ms = perf.timed(lambda: os.fsync(fd))
        stage_wait_ms = 0
        if fast and presync and not memory:
            stage_wait_ms = prepare_ranges(generation, 'prepared')
        # Diagnostics are outside the reported checkpoint operation time.
        previous_ptes = pagemap()
        trajectory_ptes = page_state.read(trajectory.mappings()) if trajectory else []
        wb_before = writeback_snapshot(control, view) if resident else None
        protocol_before = channel.wait_ns
        start = time.perf_counter_ns()
        if dax:
            before = a10.status(control, view)
            prep, prepare_ms = perf.timed(lambda: a12.command(control, 26 if memory else 24 if fast else 6, view, generation, fd=fd))
            after = a10.status(control, view)
            wb_prepared = writeback_snapshot(control, view) if resident else None
            if fast:
                dump_ms = 0
                memory_changes = {}
                if memory:
                    description, dump_ms = perf.timed(lambda: memory_description(generation, frozen=True))
                    assert description['revision'] == prep.count
                    memory_changes = dict(memory_description=description)
                emit('PREPARED', dict(generation=generation, count=prep.count, staged=True, **memory_changes))
                frame = channel.receive(f'reserved-{generation}.json')
                _, tail_stage_ms = perf.timed(lambda: stage_ranges(frame, generation))
            else:
                changes = (a12.Change * prep.count)()
                _, dump_ms = perf.timed(lambda: a12.command(control, 8, view, generation,
                                    entries=C.addressof(changes), count=len(changes)))
                if install_handoff:
                    emit('PREPARED', struct.pack('<Q', generation) + C.string_at(changes, C.sizeof(changes)))
                else:
                    emit('PREPARED', dict(generation=generation, changes=[dict(logical=e.logical, offset=e.offset) for e in changes]))
                channel.receive(f'reserved-{generation}.json')
            _, detach_ms = perf.timed(lambda: a12.command(control, 7, view, generation))
            emit('DETACHED', generation)
            if fast:
                delta = channel.receive(f'install-{generation}.json')
                durable_ack_ms = (time.perf_counter_ns() - start) / 1e6
                fresh = os.open('/dev/vdb', os.O_RDWR)
                try:
                    _, install_ms = perf.timed(lambda: a12.command(control, 21, view, generation,
                        fd=fresh, count=delta['pages'], scanned_inodes=delta['revision'], sealed_layer=delta['sealed_layer']))
                finally:
                    os.close(fresh)
                if inplace:
                    _, pool_attach_ms = perf.timed(lambda: attach_pool(delta['next_pool']))
                    install_ms += pool_attach_ms
                receipts_ms = tail_stage_ms
            elif install_handoff:
                payload = channel.receive(f'handoff-{generation}.bin')
                times = (C.c_double * 2)()
                fresh = os.open('/dev/vdb', os.O_RDWR)
                try:
                    error = install_handoff(control, view, fresh, generation, payload, len(payload), times)
                    if error:
                        raise OSError(-error, 'checkpoint handoff')
                finally:
                    os.close(fresh)
                receipts_ms, install_ms = times
            else:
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
            remaining = a10.status(control, view)['private_pages'] if resident else 0
            assert remaining == 0
            # Optional bounded EPT warmup; accounted inside application pause.
            warm_count = min(config.get('warm_pages', 0), pages)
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
            durable_ack_ms = (time.perf_counter_ns() - start) / 1e6
            _, thaw_ms = perf.timed(lambda: fcntl.ioctl(mountfd, 0xc0045878, 0))
            extra = {}
        pause_wall_ms = (time.perf_counter_ns() - start) / 1e6
        if memory:
            emit('RESUMED', dict(generation=generation, guest_monotonic_ns=time.monotonic_ns(),
                                pause_wall_ms=pause_wall_ms))
        new_ptes = pagemap()
        early_cow_ms = None
        if memory and config.get('next_fsync'):
            # Same bytes retain the snapshot oracle while exercising the next
            # upper's FLUSH dependency before full-copy validation delays it.
            tick = time.perf_counter_ns()
            mapping.write(first * PAGE, bytes(expected[first * PAGE:(first+1) * PAGE]))
            early_cow_ms = (time.perf_counter_ns()-tick)/1e6
            _, extra['next_fsync_ms'] = perf.timed(lambda: os.fsync(fd))
            extra['next_fsync_after_resume_ms'] = (tick-start)/1e6-pause_wall_ms
        changed_pages = set(range(first, first + pages))
        if cow_page is not None:
            changed_pages.add(cow_page)
        pte_state = page_state.compare(previous_ptes, new_ptes, changed_pages)
        trajectory_pte_state = None
        if trajectory:
            hot_pages, offset = set(), 0
            for _, length in trajectory.mappings():
                hot_pages.update(range(offset, offset + 2048))
                offset += length // PAGE
            trajectory_pte_state = page_state.compare(trajectory_ptes,
                page_state.read(trajectory.mappings()), hot_pages)
        handoff = {}
        if resident:
            present = sum(e >> 63 for e in new_ptes)
            unchanged = [p for p in range(size // PAGE) if not first <= p < first + pages and p != cow_page]
            if not fast:
                assert present == size // PAGE, 'INSTALL left previously mapped pages absent'
            assert all(previous_ptes[p] == new_ptes[p] for p in unchanged), 'unchanged shared PTE changed'
            mask = (1 << 55) - 1
            if inplace:
                assert all((previous_ptes[p] >> 63 == 0) or
                    (new_ptes[p] >> 63 and previous_ptes[p] & mask == new_ptes[p] & mask)
                    for p in range(size // PAGE)), 'in-place seal moved a present PFN'
            else:
                assert all((previous_ptes[p] & mask) != (new_ptes[p] & mask) for p in range(first, first + pages) if previous_ptes[p] >> 63)
            assert remaining == 0
            handoff = dict(present_before_first_access=present, unchanged_ptes=len(unchanged),
                changed_pfns=0 if inplace else pages, private_pages_after_install=remaining)
        if dax: extra['handoff'] = handoff
        if config.get('write_workload'):
            expected[first * PAGE:(first + pages) * PAGE] = bytes([65 + r % 26]) * pages * PAGE
        # Separate faults from copying a whole Python bytes object.
        def touch():
            return touch_pages(mapping.address, size)
        faults_before = resource.getrusage(resource.RUSAGE_SELF)
        checksum, refault_ms = perf.timed(touch)
        faults_after = resource.getrusage(resource.RUSAGE_SELF)
        assert checksum == sum(expected[::PAGE])
        _, warm_touch_ms = perf.timed(touch)
        if config.get('measure_copy'):
            copied, copy_ms = perf.timed(mapping.read)
            assert copied == expected
            del copied
            extra['full_copy_ms'] = copy_ms
            extra['full_copy_bytes'] = size
        else:
            assert mapping.read() == expected
        assert os.pread(fd, size, 0) == expected
        if trajectory:
            first_faults_before = resource.getrusage(resource.RUSAGE_SELF)
            _, first_ms = perf.timed(trajectory.touch)
            first_faults_after = resource.getrusage(resource.RUSAGE_SELF)
            _, second_ms = perf.timed(trajectory.touch)
            _, hot_ms = perf.timed(lambda: trajectory.touch(True))
            extra['trajectory'] = dict(active_seconds=trajectory.active_seconds, elapsed_active_seconds=trajectory.elapsed_seconds,
                application_write_bytes=trajectory.bytes(), first_touch_ms=first_ms,
                first_touch_minor_faults=first_faults_after.ru_minflt - first_faults_before.ru_minflt,
                first_touch_major_faults=first_faults_after.ru_majflt - first_faults_before.ru_majflt,
                page_table=trajectory_pte_state,
                runtime_stage_drain_ms=trajectory.last_prepare_drain_ms,
                runtime_stage_drain_total_ms=trajectory.prepare_drain_ms,
                pause_with_stage_drain_ms=pause_wall_ms + trajectory.last_prepare_drain_ms,
                pause_with_stage_drain_plus_first_ms=pause_wall_ms + trajectory.last_prepare_drain_ms + first_ms,
                second_touch_ms=second_ms, hot_touch_ms=hot_ms,
                pause_plus_first_ms=pause_wall_ms + first_ms,
                full_pages=config['dataset_mib'] * 256, hot_pages=8192)
            trajectory.verify()
            extra['trajectory']['expected_hot_sha256'] = trajectory.hashes()
        # First write after activation measures COW while preserving snapshot contents.
        cow_start = time.perf_counter_ns()
        if early_cow_ms is None:
            mapping.write(first * PAGE, bytes(expected[first * PAGE:(first + 1) * PAGE]))
        first_cow_ms = early_cow_ms if early_cow_ms is not None else (time.perf_counter_ns() - cow_start) / 1e6
        cow_page = first
        retirement = None
        if fast:
            class Stats(C.Structure):
                _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32)] + [(n, C.c_uint64) for n in
                    ('retired_bytes','retire_ns','retired_epochs','tail_pages','tail_chunks')]
            counters = ioctl(control, 23, Stats(id=view))
            retirement = {n: getattr(counters,n) for n,_ in Stats._fields_[2:]}
        mixed = None
        seconds = config.get('post_resume_seconds', 0)
        if seconds:
            import random
            rng = random.Random(17017)
            latencies = []
            mixed_start = time.perf_counter_ns()
            deadline = mixed_start + int(seconds * 1e9)
            while time.perf_counter_ns() < deadline:
                offset = rng.randrange(size // PAGE) * PAGE
                value = bytes(expected[offset:offset+PAGE])
                tick = time.perf_counter_ns()
                if len(latencies) & 1:
                    assert os.pwrite(fd, value, offset) == PAGE
                else:
                    assert os.pread(fd, PAGE, offset) == value
                latencies.append(time.perf_counter_ns() - tick)
            elapsed = time.perf_counter_ns() - mixed_start
            latencies.sort()
            mixed = dict(operations=len(latencies), seconds=elapsed/1e9,
                mib_per_second=len(latencies)*PAGE/(1<<20)/(elapsed/1e9),
                p50_ns=latencies[len(latencies)//2], p95_ns=latencies[len(latencies)*95//100],
                p99_ns=latencies[len(latencies)*99//100])
        emit('FINISHED', dict(application=app_round, generation=generation, scenario=scenario, pages=pages,
            trajectory_wall_ms=(time.perf_counter_ns()-round_start)/1e6,
            post_resume_mixed=mixed, write_diagnostic=write_diagnostic,
            page_table=pte_state, runtime_stage=runtime_stages.get(generation,
                dict(calls=0, elapsed_ms=0, cpu_ms=0, added_pages=0)),
            stage_wait_ms=stage_wait_ms, first_cow_ms=first_cow_ms, retirement=retirement,
            write_end_to_resume_ms=(start - write_end) / 1e6 + pause_wall_ms,
            request_to_memory_ack_ms=durable_ack_ms if memory else None,
            request_to_durable_ack_ms=durable_ack_ms if (fast or not dax) and not memory else None,
            write_end_to_durable_ack_ms=(start - write_end) / 1e6 + durable_ack_ms if (fast or not dax) and not memory else None, write_ms=write_ms, fsync_ms=fsync_ms, prepare_ms=prepare_ms,
            thaw_ms=thaw_ms, pause_wall_ms=pause_wall_ms, refault_ms=refault_ms,
            warm_touch_ms=warm_touch_ms,
            guest_minor_faults=faults_after.ru_minflt - faults_before.ru_minflt,
            guest_major_faults=faults_after.ru_majflt - faults_before.ru_majflt, pause_plus_first_ms=pause_wall_ms + refault_ms,
            protocol_wait_ms=(channel.wait_ns - protocol_before) / 1e6, **extra))
        channel.receive(f'finished-{generation}.json')
        if memory:
            a12.command(control, 27, view, generation)
    if trajectory:
        if config['trajectory'] == 'burst':
            trajectory.run(2, config['rounds'] + 2)
        trajectory.verify()
        emit('TRACE_DONE', dict(active_seconds=trajectory.active_seconds, elapsed_active_seconds=trajectory.elapsed_seconds,
            application_write_bytes=trajectory.bytes()))
        trajectory.close()
    mapping.close()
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
