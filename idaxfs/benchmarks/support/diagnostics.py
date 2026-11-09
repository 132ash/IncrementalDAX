"""Guest-only diagnostics collected after timed I/O and outside benchmark counters."""
from bisect import bisect_right
import fcntl
import json
import os
from pathlib import Path
import struct


def profile_symbols(stdout):
    addresses = set()
    for line in stdout.splitlines():
        row = json.loads(line)
        if row['test'] == 'profile_stacks':
            addresses.update(ip for stack in row['stacks'] for ip in stack['ips'])
    functions = []
    for line in Path('/proc/kallsyms').read_text().splitlines():
        words = line.split()
        if len(words) >= 3 and words[1] in ('t', 'T', 'w', 'W') and int(words[0], 16):
            functions.append((int(words[0], 16), words[2]))
    functions.sort()
    starts = [address for address, _ in functions]
    result = {}
    for raw in sorted(addresses):
        address = int(raw, 16)
        index = bisect_right(starts, address)-1
        if index >= 0 and address-starts[index] < 65536:
            result[raw] = dict(symbol=functions[index][1], address=hex(starts[index]),
                               offset=address-starts[index])
    return dict(test='profile_symbols', nokaslr='nokaslr' in Path('/proc/cmdline').read_text().split(),
                kernel_release=os.uname().release, lookup='guest kallsyms nearest text symbol',
                requested_addresses=len(addresses), resolved_addresses=len(result), symbols=result)


def slab_snapshot(name):
    root = Path('/sys/kernel/slab') / name
    result = dict(name=name, available=root.exists())
    if not root.exists():
        return result
    result['sysfs'] = {key: (root/key).read_text().strip() for key in
        ('object_size', 'slab_size', 'objects', 'slabs', 'order', 'objs_per_slab', 'partial', 'cpu_slabs')
        if (root/key).exists()}
    for line in Path('/proc/slabinfo').read_text().splitlines():
        words = line.split()
        if words and words[0] == name:
            result['slabinfo'] = line
            at = words.index('slabdata')
            result['resident_slab_bytes'] = int(words[5]) * int(words[at+2]) * os.sysconf('SC_PAGE_SIZE')
            break
    return result


def memory_snapshot(attached, stage):
    fields = ('resident_pages', 'resident_limit', 'peak_resident_pages', 'changed_pages',
              'dirty_pages', 'mmap_retained_pages', 'evictions', 'reloads', 'pressure_write_pages',
              'file_entries', 'file_chunks', 'state_chunks', 'cache_metadata_bytes', 'private_metadata_bytes')
    result = dict(test='metadata_snapshot', stage=stage,
                  slabs=[slab_snapshot('idax_state_chunk'), slab_snapshot('kmalloc-2k')])
    if attached:
        buffer = bytearray(struct.pack('=II14Q', attached['view'], 0, *([0]*14)))
        fcntl.ioctl(attached['control'], (3 << 30) | (len(buffer) << 16) | (ord('I') << 8) | 16, buffer, True)
        result['cache'] = dict(zip(fields, struct.unpack('=II14Q', buffer)[2:]))
        dedicated = result['slabs'][0]
        parameters = [Path('/sys/module')/name/'parameters/state_slab' for name in ('idax', 'upper')]
        enabled = dedicated['available']
        for parameter in parameters:
            if parameter.exists():
                result['state_slab_parameter'] = parameter.read_text().strip()
                enabled &= result['state_slab_parameter'].lower() in ('1', 'y', 'yes', 'true', 'on')
        # This is a computed occupied-slot total, distinct from slab-page residency.
        slot_bytes = int(dedicated['sysfs']['slab_size']) if enabled else 2048
        result['state_chunk_allocated_slot_bytes'] = result['cache']['state_chunks'] * slot_bytes
        result['state_chunk_slot_size'] = slot_bytes
        result['state_chunk_slot_method'] = 'dedicated slab sysfs slot size' if enabled else 'kmalloc-2k allocation class'
    return result
