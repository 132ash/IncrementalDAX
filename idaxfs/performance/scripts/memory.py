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
        try:
            children = (task / 'children').read_text().split()
        except FileNotFoundError:
            continue
        for child in children:
            result.update(descendants(int(child)))
    return result


def smaps(pid):
    rows = Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines()
    values = {name: int(value.split()[0]) * 1024
        for name, value in (line.split(':', 1) for line in rows if ':' in line)
        if value.strip().endswith('kB')}
    fields = Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()
    values['host_counters'] = dict(minor_faults=int(fields[7]), major_faults=int(fields[9]),
        user_seconds=int(fields[11])/os.sysconf('SC_CLK_TCK'),
        system_seconds=int(fields[12])/os.sysconf('SC_CLK_TCK'))
    # Kernel-maintained lifetime RSS high-water mark also captures allocations
    # that disappeared before READY. It is not a simultaneous physical union.
    status = Path(f'/proc/{pid}/status').read_text().splitlines()
    values['host_page_table_bytes'] = next(int(line.split()[1])*1024
        for line in status if line.startswith('VmPTE:'))
    values['file_pmd_mapped_bytes'] = sum(int(line.split()[1])*1024
        for line in Path(f'/proc/{pid}/smaps').read_text().splitlines() if line.startswith('FilePmdMapped:'))
    values['process_peak_rss_bytes'] = next(int(line.split()[1])*1024
        for line in status if line.startswith('VmHWM:'))
    return values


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
                    if not Path(f'/proc/{pid}').exists():
                        raise ProcessLookupError(pid)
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


def backing_positions(pid, backing_ids):
    """Resident source PFNs keyed by backing identity and byte offset."""
    result = {}
    with open(f'/proc/{pid}/pagemap', 'rb', buffering=0) as stream:
        for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
            fields = line.split(maxsplit=5)
            device = os.makedev(*(int(value, 16) for value in fields[3].split(':')))
            identity = (device, int(fields[4]))
            if identity not in backing_ids:
                continue
            start, end = (int(value, 16) for value in fields[0].split('-'))
            offset = int(fields[2], 16)
            for address in range(start, end, PAGE * 8192):
                size = min(PAGE * 8192, end-address)
                data = os.pread(stream.fileno(), size // PAGE * 8, address // PAGE * 8)
                if len(data) != size // PAGE * 8:
                    if not Path(f'/proc/{pid}').exists():
                        raise ProcessLookupError(pid)
                    raise RuntimeError(f'short source pagemap read: {pid}')
                for index, (value,) in enumerate(struct.iter_unpack('Q', data)):
                    if value & PRESENT:
                        if not value & PFN:
                            raise RuntimeError(f'source PFN unavailable: {pid}')
                        key = (*identity, offset + address-start + index*PAGE)
                        previous = result.setdefault(key, value & PFN)
                        if previous != value & PFN:
                            raise RuntimeError(f'one source offset has different PFNs: {pid}')
    return result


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
    # Exclude this observer and its launch helpers, while retaining all other
    # runtime auxiliaries and the controller in the expanded deployment union.
    excluded = set()
    ancestor = os.getpid()
    controller_pid = request.get('controller_pid')
    while ancestor and ancestor != controller_pid:
        excluded.add(ancestor)
        status = Path(f'/proc/{ancestor}/status').read_text()
        ancestor = int(next(line.split()[1] for line in status.splitlines() if line.startswith('PPid:')))
    extra_processes = {}
    if controller_pid:
        for pid in descendants(controller_pid) - excluded - processes.keys():
            extra_processes[pid] = dict(pid=pid, role='controller' if pid == controller_pid else 'auxiliary')
    # Open-but-unlinked experiment objects remain part of the account.
    roots = tuple(str(Path(root).resolve()) + '/' for root in request.get('backing_roots', []))
    for pid in [*processes, *extra_processes]:
        for fd in Path(f'/proc/{pid}/fd').glob('*'):
            try:
                target = os.readlink(fd)
                if roots and target.startswith(roots) and target.endswith(' (deleted)'):
                    st = fd.stat()
                    if st.st_size and __import__('stat').S_ISREG(st.st_mode):
                        paths.setdefault((st.st_dev, st.st_ino), fd)
            except FileNotFoundError:
                continue
    # Capture PSS before the observer temporarily maps resident backing pages.
    vanished = []
    for collection in (processes, extra_processes):
        for pid, item in list(collection.items()):
            try:
                item.update(smaps(pid))
            except (FileNotFoundError, ProcessLookupError):
                vanished.append(pid)
                del collection[pid]
    controller = smaps(request['controller_pid']) if 'controller_pid' in request else None
    union, file_union, qemu_counts = set(), set(), Counter()
    for pid, item in list(processes.items()):
        try:
            pages, mapped, special = process_pages(pid, paths)
        except (FileNotFoundError, ProcessLookupError):
            vanished.append(pid)
            del processes[pid]
            continue
        if item['Pss'] and not pages:
            raise RuntimeError(f'physical page numbers are unavailable for process {item["pid"]}')
        union.update(pages)
        file_union.update(mapped)
        item.update(unique_resident_bytes=len(pages) * PAGE, special_pagemap_entries=special)
        if item['role'] == 'qemu':
            qemu_counts.update(mapped)
    backing = set()
    categories = {name: set() for name in ("source_body", "source_index", "snapshots", "other_backing")}
    files = []
    for path in paths.values():
        pages = resident_file(path)
        backing.update(pages)
        category = ('snapshots' if path.suffix in ('.state', '.qcow2') else
                    'source_body' if path.suffix == '.data' else
                    'source_index' if path.suffix in ('.index','.nodes') else 'other_backing')
        categories[category].update(pages)
        st = path.stat()
        files.append(dict(path=str(path), category=category, device=st.st_dev, inode=st.st_ino, logical_bytes=st.st_size,
            allocated_bytes=st.st_blocks * 512, resident_bytes=len(pages) * PAGE))
    rows = list(processes.values())
    expanded = union | backing
    extra_files = []
    for value in request.get('extra_backing', []):
        path = Path(value)
        pages = resident_file(path)
        expanded.update(pages)
        categories["other_backing"].update(pages)
        extra_files.append(dict(path=str(path), logical_bytes=path.stat().st_size,
                               resident_bytes=len(pages) * PAGE))
    for pid, item in list(extra_processes.items()):
        try:
            pages, mapped, special = process_pages(pid, paths)
        except (FileNotFoundError, ProcessLookupError):
            vanished.append(pid)
            del extra_processes[pid]
            continue
        expanded.update(pages)
        item.update(unique_resident_bytes=len(pages) * PAGE, special_pagemap_entries=special)
    assigned = set()
    partition = {}
    for name, pages in [*categories.items(), ('other_workers', union), ('controller_auxiliary', expanded)]:
        partition[name] = len(pages - assigned) * PAGE
        assigned.update(pages)
    assert assigned == expanded
    assert sum(partition.values()) == len(expanded) * PAGE
    host_kernel = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        name, value = line.split(':', 1)
        if name in ('Slab', 'SReclaimable', 'SUnreclaim', 'PageTables', 'SecPageTables', 'KernelStack'):
            host_kernel[name] = int(value.split()[0]) * 1024
    offset_comparison = None
    if request.get('compare_source_offsets'):
        qemus = [p for p in rows if p['role'] == 'qemu']
        positions = []
        live_qemus = []
        for item in qemus:
            try:
                positions.append(backing_positions(item['pid'], paths))
                live_qemus.append(item)
            except (FileNotFoundError, ProcessLookupError):
                vanished.append(item['pid'])
        qemus = live_qemus
        all_pairs = request['compare_source_offsets'] == 'all_pairs'
        if not all_pairs and len(positions) != 2:
            raise ValueError('source-offset comparison requires exactly two QEMUs')
        comparisons = []
        for left in range(len(positions)):
            for right in range(left + 1, len(positions)):
                common = positions[left].keys() & positions[right].keys()
                equal = sum(positions[left][key] == positions[right][key] for key in common)
                body_ids={identity for identity,path in paths.items() if Path(path).suffix=='.data'}
                body=sum(key[:2] in body_ids for key in common)
                comparisons.append(dict(pids=[qemus[left]['pid'], qemus[right]['pid']],
                    common_bytes=len(common)*PAGE, equal_pfn_bytes=equal*PAGE,
                    **(dict(common_body_bytes=body*PAGE) if any(p.suffix=='.nodes' for p in paths.values()) else {}),
                    different_pfn_bytes=(len(common)-equal)*PAGE))
        offset_comparison = comparisons if all_pairs else {
            key: value for key, value in comparisons[0].items() if key != 'pids'}
    cache = None
    if request.get('guest_cache'):
        from agent_cache_observer import host_pages
        guest_file_pages, cache_rows = host_pages(request['guest_cache'])
        cache = dict(guest_file_cache_union_bytes=len(guest_file_pages)*PAGE,
                     classification='regular_file' if all('regular_file_ranges' in row['guest'] for row in request['guest_cache']) else 'file_lru',
                     file_data_cache_union_bytes=len(guest_file_pages | categories['source_body'])*PAGE,
                     guest_source_overlap_bytes=len(guest_file_pages & categories['source_body'])*PAGE,
                     instances=cache_rows,
                     scope='guest regular-file cache and host source-body cache, deduplicated by host PFN; guest directory/block caches and snapshots excluded')
    return dict(file_cache=cache, partition_bytes=partition, partition_sum_bytes=sum(partition.values()), processes=rows, files=files, extra_files=extra_files,vanished_during_observation=vanished,
        source_offset_comparison=offset_comparison,
        auxiliary_processes=list(extra_processes.values()),
        expanded_physical_union_bytes=len(expanded) * PAGE,
        auxiliary_private_bytes=sum(p.get('Private_Clean', 0) + p.get('Private_Dirty', 0)
                                    for p in extra_processes.values()),
        host_kernel_global_bytes=host_kernel,
        host_kernel_scope='global counters only; not an attributed per-group charge',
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
