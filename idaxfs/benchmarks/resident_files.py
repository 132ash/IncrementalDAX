#!/usr/bin/env python3
"""Observe resident backing-file PFNs without bringing nonresident pages into memory."""
import ctypes as C
import json
import mmap
import os
from pathlib import Path
import struct
import sys


def inspect(path):
    size = path.stat().st_size
    if not size:
        return dict(path=str(path), bytes=0, resident_pages=0, pfns=[])
    pages = (size + 4095) // 4096
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_COPY) as mapping:
        buffer = (C.c_char * size).from_buffer(mapping)
        address = C.addressof(buffer)
        resident = (C.c_ubyte * pages)()
        libc = C.CDLL(None, use_errno=True)
        assert libc.mincore(C.c_void_p(address), C.c_size_t(size), resident) == 0
        pfns = []
        with open('/proc/self/pagemap', 'rb', buffering=0) as pm:
            for index, value in enumerate(resident):
                if value & 1:
                    _ = mapping[index * 4096]
                    entry, = struct.unpack('Q', os.pread(pm.fileno(), 8, (address // 4096 + index) * 8))
                    assert entry >> 63 and entry & ((1 << 55) - 1)
                    pfns.append(entry & ((1 << 55) - 1))
        del buffer
    return dict(path=str(path), bytes=size, resident_pages=len(pfns), pfns=pfns)


if __name__ == '__main__':
    print(json.dumps([inspect(Path(p)) for p in json.loads(Path(sys.argv[1]).read_text())]))
