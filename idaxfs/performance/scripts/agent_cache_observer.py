"""Translate guest file-cache PFNs through QEMU RAM into host physical pages."""
import os
from pathlib import Path
import re
import struct


def requests(sessions):
    from metrics import daemon_pid
    rows = []
    for session in sorted(sessions, key=lambda s: s.slot):
        value = session.call('agent-page-cache')
        qmp = session.guest.vm.qmp
        mappings = []
        for region in value['ram']:
            first = (region['start']+4095)//4096*4096
            last = region['end']//4096*4096-1
            if first > last:
                continue
            addresses = []
            for address in (first, last):
                reply = qmp.execute('human-monitor-command', {'command-line':f'gpa2hva {address:#x}'})
                match = re.search(r' is (0x[0-9a-f]+)', reply)
                if not match:
                    raise ValueError('QEMU RAM translation failed: '+reply)
                addresses.append(int(match[1], 16))
            if addresses[1]-addresses[0] != last-first:
                raise ValueError('guest RAM range is not linear')
            mappings.append(dict(gpa=first, length=last-first+1, hva=addresses[0]))
        rows.append(dict(slot=session.slot, role=session.role,
                         pid=daemon_pid(session.guest.vm.process.pid, 'qemu-system-x86_64'),
                         mappings=mappings, guest=value))
    return rows


def host_pages(rows):
    union = set()
    summaries = []
    for row in rows:
        pages = set()
        missing = 0
        with open(f'/proc/{row["pid"]}/pagemap', 'rb', buffering=0) as stream:
            for first, count in row['guest'].get('regular_file_ranges', row['guest']['file_lru_ranges']):
                address, end = first*4096, (first+count)*4096
                while address < end:
                    region = next(m for m in row['mappings'] if m['gpa'] <= address < m['gpa']+m['length'])
                    stop = min(end, region['gpa']+region['length'], address+(65536*4096))
                    hva = region['hva']+address-region['gpa']
                    data = os.pread(stream.fileno(), (stop-address)//4096*8, hva//4096*8)
                    if len(data) != (stop-address)//4096*8:
                        raise RuntimeError('short host pagemap read')
                    for (entry,) in struct.iter_unpack('Q', data):
                        if entry & (1 << 63):
                            pfn = entry & ((1 << 55)-1)
                            if not pfn:
                                raise RuntimeError('host PFNs unavailable')
                            pages.add(pfn)
                        else:
                            missing += 1
                    address = stop
        union.update(pages)
        summaries.append(dict(slot=row['slot'], role=row['role'],
                              guest_file_lru_pages=row['guest']['file_lru_pages'],
                              guest_regular_file_pages=row['guest'].get('regular_file_pages'),
                              file_lru_classes=row['guest'].get('file_lru_classes'),
                              host_resident_bytes=len(pages)*4096, absent_host_ptes=missing,
                              guest_census_ns=row['guest']['end_ns']-row['guest']['start_ns']))
    return union, summaries
