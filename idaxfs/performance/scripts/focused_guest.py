#!/usr/bin/env python3
"""Diagnostic file IO and retained-view chains over the normal checkpoint API."""
import ctypes as C
import fcntl
import json
import mmap
import os
from pathlib import Path
import struct
import subprocess
import sys
import time

sys.path[:0] = ['/host/performance/scripts', '/host/benchmarks/support']
from guest import load_seal, memory_state
from control_channel import guest_channel
from guest_api import a10
from guest_test import create, destroy, ioctl


def main():
    channel = guest_channel()
    params = dict(value.split('=', 1) for value in Path('/proc/cmdline').read_text().split() if '=' in value)
    work = Path('/host') / params['idax.run']
    config = json.loads((work / 'config.json').read_text())
    spec = json.loads((Path(config['inputs']) / 'workload.json').read_text())
    dax = config['system'] == 'idax'
    control = view = None
    seal = load_seal()
    if dax:
        control = os.open('/dev/idax-control', os.O_RDWR)
        view = create(control, json.loads((work / 'table.json').read_text()))
        a10.attach(control, view, '/dev/vdb')
        ioctl(control, 14, seal.Resident(view, 0, spec['filesystem_bytes'] // 4096), False)
        seal.attach(control, view, json.loads((work / 'pool.json').read_text()))
    root = a10.mount(f'/dev/idax{view}' if dax else '/dev/vdb', 'memory-qualification', reference=not dax)
    held = []
    expected = bytearray(64 * 4096)
    history = root / 'history'
    restore = config.get('restore_words')
    if restore is not None:
        expected = bytearray(b''.join(struct.pack('<Q', word) * 512 for word in restore))
    else:
        history.write_bytes(expected)
    fd = os.open(history, os.O_RDWR)
    read_times = []
    if restore is not None:
        for _ in range(2):
            start = time.perf_counter_ns()
            value = os.pread(fd, len(expected), 0)
            read_times.append((time.perf_counter_ns()-start)/1e6)
            assert value == expected
        with mmap.mmap(fd, len(expected), prot=mmap.PROT_READ) as mapping:
            assert mapping[:] == expected
    sync_start = time.perf_counter_ns()
    os.fsync(fd)
    sync_ms = (time.perf_counter_ns()-sync_start)/1e6
    channel.send('READY', dict(kernel=os.uname().release, guest_memory=memory_state(control),
        restore_read_ms=read_times, immediate_fsync_ms=sync_ms))

    def check_held():
        for item in held:
            if item['mapping'][:] != item['expected']:
                raise RuntimeError('retained mmap bytes changed')

    def io_counters():
        if not dax:
            return None
        out = {}
        for name, number, count in [('access', 17, 10), ('writeback', 19, 57), ('cache', 16, 14)]:
            class Counters(C.Structure):
                _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('values', C.c_uint64 * count)]
            row = Counters(id=view)
            ioctl(control, number, row)
            out[name] = list(row.values)
        return out

    while True:
        command = channel.receive('COMMAND')
        operation = command['operation']
        if operation == 'stop':
            break
        if operation == 'io-init':
            started, cpu_started = time.perf_counter_ns(), time.process_time_ns()
            path = root / 'io-probe'
            with path.open('wb') as stream:
                data = b'Q' * (1 << 20)
                for _ in range(256):
                    stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            channel.send('RESULT', dict(bytes=256 << 20, guest_memory=memory_state(control),
                elapsed_ns=time.perf_counter_ns()-started, cpu_ns=time.process_time_ns()-cpu_started,
                counters=io_counters()))
        elif operation == 'io':
            counters_before = io_counters()
            before = list(map(int, Path('/sys/block/vdb/stat').read_text().split()))
            result = subprocess.run(['/host/build/memory-io-probe', str(root / 'io-probe'),
                *map(str, command['arguments'])], capture_output=True, text=True, check=True)
            after = list(map(int, Path('/sys/block/vdb/stat').read_text().split()))
            channel.send('RESULT', dict(json.loads(result.stdout), guest_block_stat_delta=[b-a for a,b in zip(before, after)],
                counters_before=counters_before, counters_after=io_counters(),
                guest_memory=memory_state(control)))
        elif operation == 'write':
            generation, page = command['generation'], command['page']
            value = struct.pack('<Q', generation) * 512
            # Partial/cross-page updates use explicit byte references.
            assert os.pwrite(fd, value, page * 4096) == 4096
            expected[page*4096:(page+1)*4096] = value
            check_held()
            channel.send('RESULT', dict(bytes=4096))
        elif operation == 'aliases':
            original = bytes(3*4096) + b'B'*4096 + b'C'*4096 + bytes(3*4096)
            alias_fd = os.open(root / 'aliases', os.O_RDWR)
            assert os.pread(alias_fd, len(original), 0) == original
            assert os.pread(alias_fd, 8197, 4093) == original[4093:4093+8197]
            alias_map = mmap.mmap(alias_fd, len(original), flags=mmap.MAP_SHARED,
                                  prot=mmap.PROT_READ | mmap.PROT_WRITE)
            assert alias_map[:] == original
            address = C.addressof(C.c_char.from_buffer(alias_map))
            with open('/proc/self/pagemap', 'rb', buffering=0) as pm:
                pfns = [value & ((1 << 55)-1) for value in struct.unpack('8Q',
                    os.pread(pm.fileno(), 64, address//4096*8))]
            assert all(pfns[i] == pfns[0] for i in (1,2,5,6,7))
            expected_alias = bytearray(original)
            assert os.pwrite(alias_fd, b'abcdef', 4094) == 6
            expected_alias[4094:4100] = b'abcdef'
            assert alias_map[:] == expected_alias
            alias_map[2*4096+10:2*4096+13] = b'XYZ'
            expected_alias[2*4096+10:2*4096+13] = b'XYZ'
            alias_map.flush()
            assert os.pread(alias_fd, len(expected_alias), 0) == expected_alias
            assert alias_map[:] == expected_alias
            alias_map.close()
            os.fsync(alias_fd)
            os.close(alias_fd)
            channel.send('RESULT', dict(read_pread_mmap_cow='PASS', zero_alias_pfns=pfns,
                expected_hex=expected_alias.hex()))
        elif operation == 'hold':
            old_view = create(control, command['table'])
            mount = Path(f'/mnt/held-{old_view}')
            mount.mkdir(exist_ok=True)
            subprocess.run(['mount', '-t', 'ext4', '-o', 'ro,noload,dax=always',
                            f'/dev/idax{old_view}', str(mount)], check=True)
            old_fd = os.open(mount / 'history', os.O_RDONLY)
            mapping = mmap.mmap(old_fd, len(expected), prot=mmap.PROT_READ)
            os.close(old_fd)
            assert mapping[:] == expected
            held.append(dict(view=old_view, mount=mount, mapping=mapping, expected=bytes(expected)))
            while len(held) > command['window']:
                item = held.pop(0)
                item['mapping'].close()
                subprocess.run(['umount', str(item['mount'])], check=True)
                destroy(control, item['view'])
            channel.send('RESULT', dict(readers=len(held)))
        elif operation == 'checkpoint':
            generation = command['generation']
            channel.receive('CUT')
            requested = time.perf_counter_ns()
            if dax:
                class Change(C.Structure):
                    _fields_ = [('logical', C.c_uint64), ('offset', C.c_uint64)]
                class Range(C.Structure):
                    _fields_ = [('extent', seal.Extent), ('physical', C.c_uint64)]
                prepared = seal.command(control, 26, view, generation, fd=fd)
                changes = (Change * prepared.count)()
                seal.command(control, 28, view, generation, entries=C.addressof(changes), count=prepared.count)
                channel.send('PREPARED', dict(pages=[p.logical for p in changes],
                    dirty=[p.logical for p in changes if p.offset], count=prepared.count,
                    prepare_ms=(time.perf_counter_ns()-requested)/1e6))
                frame = channel.receive('RESERVED')
                ranges = (Range * len(frame['ranges']))()
                for index, row in enumerate(frame['ranges']):
                    ranges[index] = Range(seal.Extent(*row[:5]), row[5])
                seal.command(control, 20, view, generation, entries=C.addressof(ranges), count=len(ranges),
                    scanned_inodes=frame['revision'], sealed_layer=frame['layer'])
                seal.command(control, 7, view, generation)
                channel.send('DETACHED', {})
                installed = channel.receive('INSTALL')
                fresh = os.open('/dev/vdb', os.O_RDWR)
                try:
                    seal.command(control, 21, view, generation, fd=fresh, count=prepared.count,
                        scanned_inodes=frame['revision'], sealed_layer=frame['layer'])
                finally:
                    os.close(fresh)
                seal.attach(control, view, installed['next_pool'])
                seal.command(control, 10, view, generation)
            else:
                fcntl.ioctl(fd, 0xc0045877, 0)
                channel.send('PREPARED', dict(prepare_ms=(time.perf_counter_ns()-requested)/1e6))
                channel.receive('INSTALL')
                fcntl.ioctl(fd, 0xc0045878, 0)
            channel.send('RESUMED', dict(pause_ms=(time.perf_counter_ns()-requested)/1e6))
            read_times = []
            for _ in range(2):
                start = time.perf_counter_ns()
                result = os.pread(fd, len(expected), 0)
                read_times.append((time.perf_counter_ns()-start)/1e6)
                assert result == expected
            start = time.perf_counter_ns()
            os.fsync(fd)
            sync_ms = (time.perf_counter_ns()-start)/1e6
            check_held()
            channel.send('REVISIT', dict(command_ms=read_times[0], second_read_ms=read_times[1], immediate_fsync_ms=sync_ms))
            channel.receive('DURABLE')
            if dax:
                seal.command(control, 27, view, generation)
            channel.send('COMPLETED', dict(generation=generation, guest_memory=memory_state(control)))
            channel.receive('VERIFY')
            assert os.pread(fd, len(expected), 0) == expected
            channel.send('FINISHED', dict(content='PASS'))
        else:
            raise ValueError(operation)
    check_held()
    for item in held:
        item['mapping'].close()
        subprocess.run(['umount', str(item['mount'])], check=True)
        destroy(control, item['view'])
    os.close(fd)
    subprocess.run(['umount', str(root)], check=True)
    if dax:
        destroy(control, view)
        os.close(control)
    channel.send('DRAINED', {})
    channel.close()


if __name__ == '__main__':
    main()
