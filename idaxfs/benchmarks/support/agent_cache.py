"""List guest file-LRU pages without opening workload files or reading their data."""
from pathlib import Path
import os
import struct
import time
import stat


class KernelMemory:
    """Read kernel object types using the measured x86-64 build's field offsets."""
    def __init__(self):
        self.fd = os.open('/proc/kcore', os.O_RDONLY)
        header = os.pread(self.fd, 64, 0)
        if header[:6] != b'\x7fELF\x02\x01':
            raise ValueError('expected little-endian ELF64 kcore')
        offset = struct.unpack_from('<Q', header, 32)[0]
        size, count = struct.unpack_from('<HH', header, 54)
        self.segments = []
        for index in range(count):
            entry = os.pread(self.fd, size, offset+index*size)
            kind, _, file_offset, address, _, file_bytes, _, _ = struct.unpack('<IIQQQQQQ', entry)
            if kind == 1:
                self.segments.append((address, address+file_bytes, file_offset))
        symbols = {fields[2]:int(fields[0],16) for fields in
                   (line.split() for line in Path('/proc/kallsyms').read_text().splitlines())
                   if len(fields) >= 3 and fields[2] == 'vmemmap_base'}
        self.vmemmap = struct.unpack('<Q', self.read(symbols['vmemmap_base'], 8))[0]
        self.modes = {}

    def read(self, address, size):
        start, _, offset = next(s for s in self.segments if s[0] <= address and address+size <= s[1])
        value = os.pread(self.fd, size, offset+address-start)
        if len(value) != size:
            raise RuntimeError('short kernel object read')
        return value

    def mode(self, mapping):
        if not mapping or mapping & 3:
            return 0
        if mapping not in self.modes:
            inode = struct.unpack('<Q', self.read(mapping, 8))[0]
            self.modes[mapping] = struct.unpack('<H', self.read(inode, 2))[0] if inode else 0
        return self.modes[mapping]

    def close(self):
        os.close(self.fd)


def census():
    started = time.perf_counter_ns()
    ram = []
    for line in Path('/proc/iomem').read_text().splitlines():
        address, _, name = line.partition(':')
        if name.strip() == 'System RAM':
            start, end = (int(x, 16) for x in address.strip().split('-'))
            ram.append(dict(start=start, end=end+1))
    if not ram or not any(r['start'] for r in ram):
        raise RuntimeError('guest physical addresses are unavailable')
    ranges = []
    regular_ranges = []
    classes = dict(regular=0, directory=0, block=0, other=0)
    pages = 0
    head_flags = 0
    kernel = KernelMemory()
    head_mode = 0
    with open('/proc/kpageflags', 'rb', buffering=0) as stream:
        for region in ram:
            first, last = (region['start']+4095)//4096, region['end']//4096
            for begin in range(first, last, 65536):
                count = min(65536, last-begin)
                values = os.pread(stream.fileno(), count*8, begin*8)
                # Layout verified by compiling offsetof/sizeof against the exact
                # guest .config: page=64, page.mapping=24, mapping.host=0, inode.mode=0.
                descriptors = kernel.read(kernel.vmemmap+begin*64, count*64)
                if len(values) != count*8:
                    raise RuntimeError('short guest kpageflags read')
                for offset, (flags,) in enumerate(struct.iter_unpack('Q', values)):
                    # Compound tails inherit the head's LRU/type flags.
                    if not flags & (1 << 16):
                        head_flags = flags
                    effective = head_flags if flags & (1 << 16) else flags
                    file_lru = bool(effective & (1 << 5)) and not effective & ((1 << 12) | (1 << 14))
                    if not file_lru:
                        continue
                    pfn = begin+offset
                    if not flags & (1 << 16):
                        mapping = struct.unpack_from('<Q', descriptors, offset*64+24)[0]
                        head_mode = kernel.mode(mapping)
                    kind = ('regular' if stat.S_ISREG(head_mode) else 'directory' if stat.S_ISDIR(head_mode)
                            else 'block' if stat.S_ISBLK(head_mode) else 'other')
                    classes[kind] += 1
                    if kind == 'regular':
                        if regular_ranges and regular_ranges[-1][0]+regular_ranges[-1][1] == pfn:
                            regular_ranges[-1][1] += 1
                        else:
                            regular_ranges.append([pfn, 1])
                    pages += 1
                    if ranges and ranges[-1][0]+ranges[-1][1] == pfn:
                        ranges[-1][1] += 1
                    else:
                        ranges.append([pfn, 1])
    kernel.close()
    del kernel, descriptors, values
    import ctypes
    import gc
    gc.collect()
    ctypes.CDLL(None).malloc_trim(0)
    return dict(start_ns=started, end_ns=time.perf_counter_ns(), ram=ram,
                file_lru_ranges=ranges, file_lru_pages=pages,
                regular_file_ranges=regular_ranges, regular_file_pages=classes['regular'],
                file_lru_classes=classes,
                meminfo=Path('/proc/meminfo').read_text(),
                classification='file LRU from kpageflags; regular inode mode from page.mapping.host through read-only kcore; directory/block caches separated')
