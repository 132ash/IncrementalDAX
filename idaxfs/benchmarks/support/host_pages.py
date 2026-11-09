#!/usr/bin/env python3
"""Read-only root helper: QEMU HVA -> host PFN + actual file identity + KSM flag."""
import ctypes as C
import json
import mmap
import os
from pathlib import Path
import struct
import sys

def read64(fd, offset):
    return struct.unpack('Q', os.pread(fd, 8, offset))[0]


def resident_file_pfn(pid, start, end, fields, offset):
    """Resolve an absent shared HVA PTE from an already resident file page."""
    assert fields[1].endswith('s') and int(fields[4]), 'absent anonymous/private HVA'
    with open(f'/proc/{pid}/map_files/{start:x}-{end:x}', 'rb') as stream:
        st = os.fstat(stream.fileno())
        major, minor = (int(x, 16) for x in fields[3].split(':'))
        assert st.st_ino == int(fields[4]) and (os.major(st.st_dev), os.minor(st.st_dev)) == (major, minor)
        length = min(4096, st.st_size - offset)
        assert length > 0
        with mmap.mmap(stream.fileno(), length, access=mmap.ACCESS_COPY, offset=offset) as mapping:
            mapping.madvise(mmap.MADV_RANDOM)
            buffer = (C.c_char * length).from_buffer(mapping)
            address = C.addressof(buffer)
            try:
                resident = C.c_ubyte()
                assert C.CDLL(None).mincore(C.c_void_p(address), C.c_size_t(length), C.byref(resident)) == 0
                assert resident.value & 1, 'shared backing page is not resident'
                _ = mapping[0]
                pm = os.open('/proc/self/pagemap', os.O_RDONLY)
                try:
                    entry = read64(pm, address // 4096 * 8)
                finally:
                    os.close(pm)
                assert entry >> 63 and entry & ((1 << 55) - 1)
                return entry & ((1 << 55) - 1)
            finally:
                del buffer


def main():
    result = []
    flags = os.open('/proc/kpageflags', os.O_RDONLY)
    try:
        # Some host kernels expose KPF_KSM for every anonymous folio. Check a
        # fresh, non-mergeable private page before interpreting that raw bit.
        with mmap.mmap(-1, 4096, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as control:
            control[:] = os.urandom(4096)
            buffer = (C.c_char * 4096).from_buffer(control)
            address = C.addressof(buffer)
            pm = os.open('/proc/self/pagemap', os.O_RDONLY)
            try:
                pfn = read64(pm, address // 4096 * 8) & ((1 << 55) - 1)
            finally:
                os.close(pm)
            negative_control = dict(private_anonymous=True, madvise_mergeable=False,
                pfn=pfn, kpageflags=read64(flags, pfn * 8))
            negative_control['ksm_bit'] = bool(negative_control['kpageflags'] & (1 << 21))
            del buffer
        for request in json.loads(Path(sys.argv[1]).read_text()):
            pid = request['pid']
            maps = []
            for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
                fields = line.split(maxsplit=5)
                start, end = [int(x, 16) for x in fields[0].split('-')]
                maps.append((start, end, fields))
            pm = os.open(f'/proc/{pid}/pagemap', os.O_RDONLY)
            try:
                pages = []
                for hva in request['hvas']:
                    entry = read64(pm, hva // 4096 * 8)
                    start, end, fields = next(m for m in maps if m[0] <= hva < m[1])
                    offset = int(fields[2], 16) + hva - start
                    present = bool(entry >> 63)
                    pfn = (entry & ((1 << 55) - 1) if present else
                           resident_file_pfn(pid, start, end, fields, offset))
                    assert pfn, 'hidden PFN'
                    pageflags = read64(flags, pfn * 8)
                    pages.append(dict(pfn=pfn, ksm=bool(pageflags & (1 << 21)),
                        host_pte_present=present,
                        device=fields[3], inode=int(fields[4]),
                        file_offset=offset,
                        permissions=fields[1], path=fields[5] if len(fields) > 5 else ''))
                result.append(dict(pid=pid, pages=pages, ksm_flag_negative_control=negative_control))
            finally:
                os.close(pm)
    finally:
        os.close(flags)
    print(json.dumps(result))

if __name__ == '__main__':
    main()
