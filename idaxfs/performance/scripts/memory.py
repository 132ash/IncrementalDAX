#!/usr/bin/env python3
"""Observe idle workers: process PSS and physical-page unions with backing cache."""
import argparse
from collections import Counter
import ctypes as C
import json
import mmap
import os
from pathlib import Path
import struct

PAGE = 4096
PFN = (1 << 55) - 1
PRESENT = 1 << 63


def descendants(pid):
    result = {pid}
    for task in Path(f'/proc/{pid}/task').glob('*'):
        for child in (task / 'children').read_text().split():
            result.update(descendants(int(child)))
    return result


def smaps(pid):
    rows = Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines()
    return {name: int(value.split()[0]) * 1024
        for name, value in (line.split(':', 1) for line in rows if ':' in line)
        if value.strip().endswith('kB')}


def process_pages(pid, backing_ids):
    all_pages, file_pages = set(), set()
    special = 0
    with open(f'/proc/{pid}/pagemap', 'rb', buffering=0) as stream:
        for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
            fields = line.split(maxsplit=5)
            start, end = [int(value, 16) for value in fields[0].split('-')]
            if start >= 1 << 63:  # the fixed vsyscall mapping has no pagemap entry
                continue
            device = os.makedev(*(int(value, 16) for value in fields[3].split(':')))
            backing = (device, int(fields[4])) in backing_ids
            for offset in range(start // PAGE * 8, end // PAGE * 8, 1 << 20):
                size = min(1 << 20, end // PAGE * 8 - offset)
                data = os.pread(stream.fileno(), size, offset)
                if len(data) != size:
                    raise RuntimeError(f'short pagemap read: {pid}')
                for (value,) in struct.iter_unpack('Q', data):
                    if value & PRESENT:
                        pfn = value & PFN
                        if not pfn:
                            special += 1
                        else:
                            all_pages.add(pfn)
                            if backing:
                                file_pages.add(pfn)
    return all_pages, file_pages, special


def resident_file(path):
    size = path.stat().st_size
    if not size:
        return set()
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_COPY) as mapping:
        mapping.madvise(mmap.MADV_RANDOM)
        buffer = (C.c_char * size).from_buffer(mapping)
        address = C.addressof(buffer)
        try:
            resident = (C.c_ubyte * ((size + PAGE - 1) // PAGE))()
            if C.CDLL(None).mincore(C.c_void_p(address), C.c_size_t(size), resident):
                raise OSError('mincore failed')
            pfns = set()
            with open('/proc/self/pagemap', 'rb', buffering=0) as pm:
                for index, present in enumerate(resident):
                    if present & 1:
                        _ = mapping[index * PAGE]
                        value, = struct.unpack('Q', os.pread(pm.fileno(), 8, (address // PAGE + index) * 8))
                        if not value & PRESENT or not value & PFN:
                            raise RuntimeError('resident file PFNs unavailable; run the observer through sudo')
                        pfns.add(value & PFN)
            return pfns
        finally:
            del buffer


def observe(request):
    paths = {}
    for value in request['backing']:
        path = Path(value)
        st = path.stat()
        paths.setdefault((st.st_dev, st.st_ino), path)
    processes = {}
    for item in request['processes']:
        for pid in descendants(item['pid']):
            processes.setdefault(pid, dict(pid=pid, role=item['role']))
    # Capture PSS before the observer temporarily maps resident backing pages.
    for item in processes.values():
        item.update(smaps(item['pid']))
    controller = smaps(request['controller_pid']) if 'controller_pid' in request else None
    union, file_union, qemu_counts = set(), set(), Counter()
    for item in processes.values():
        pages, mapped, special = process_pages(item['pid'], paths)
        if item['Pss'] and not pages:
            raise RuntimeError(f'physical page numbers are unavailable for process {item["pid"]}')
        union.update(pages)
        file_union.update(mapped)
        item.update(unique_resident_bytes=len(pages) * PAGE, special_pagemap_entries=special)
        if item['role'] == 'qemu':
            qemu_counts.update(mapped)
    backing = set()
    files = []
    for path in paths.values():
        pages = resident_file(path)
        backing.update(pages)
        st = path.stat()
        files.append(dict(path=str(path), logical_bytes=st.st_size,
            allocated_bytes=st.st_blocks * 512, resident_bytes=len(pages) * PAGE))
    rows = list(processes.values())
    return dict(processes=rows, files=files,
        controller_pss_bytes=controller['Pss'] if controller else None,
        qemu_pss_bytes=sum(p['Pss'] for p in rows if p['role'] == 'qemu'),
        backend_pss_bytes=sum(p['Pss'] for p in rows if p['role'] == 'backend'),
        process_pss_bytes=sum(p['Pss'] for p in rows),
        process_physical_union_bytes=len(union) * PAGE,
        backing_resident_bytes=len(backing) * PAGE,
        backing_outside_processes_bytes=len(backing - union) * PAGE,
        observed_physical_union_bytes=len(union | backing) * PAGE,
        mapped_backing_union_bytes=len(file_union) * PAGE,
        qemu_shared_backing_bytes=sum(count >= 2 for count in qemu_counts.values()) * PAGE,
        qemu_backing_duplicate_bytes=sum(count - 1 for count in qemu_counts.values()) * PAGE,
        ksm_bytes=sum(p.get('KSM', 0) for p in rows),
        scope='worker QEMU/backend resident pages plus experiment data/index cache; observer excluded')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('reading physical page numbers requires sudo')
    print(json.dumps(observe(json.loads(args.request.read_text()))))


if __name__ == '__main__':
    main()
