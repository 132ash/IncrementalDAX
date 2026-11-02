#!/usr/bin/env python3
"""Read-only root helper: QEMU HVA -> host PFN + actual file identity + KSM flag."""
import json
import os
from pathlib import Path
import struct
import sys

def read64(fd, offset):
    return struct.unpack('Q', os.pread(fd, 8, offset))[0]

def main():
    result = []
    flags = os.open('/proc/kpageflags', os.O_RDONLY)
    try:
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
                    assert entry >> 63 and entry & ((1 << 55) - 1), 'nonresident or hidden PFN'
                    pfn = entry & ((1 << 55) - 1)
                    pageflags = read64(flags, pfn * 8)
                    start, _, fields = next(m for m in maps if m[0] <= hva < m[1])
                    pages.append(dict(pfn=pfn, ksm=bool(pageflags & (1 << 21)),
                        device=fields[3], inode=int(fields[4]),
                        file_offset=int(fields[2], 16) + hva - start,
                        permissions=fields[1], path=fields[5] if len(fields) > 5 else ''))
                result.append(dict(pid=pid, pages=pages))
            finally:
                os.close(pm)
    finally:
        os.close(flags)
    print(json.dumps(result))

if __name__ == '__main__':
    main()
