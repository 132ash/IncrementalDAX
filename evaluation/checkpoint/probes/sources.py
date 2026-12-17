"""Resolve only ext4 full pages using a published (never the live) IDAX sector tree."""
from bisect import bisect_right
from contextlib import ExitStack
from functools import lru_cache
import json
import os
from pathlib import Path
from struct import unpack_from

PAGE = 4096
MASK = (1 << 54) - 1


def integer(data, offset, size=4):
    return int.from_bytes(data[offset:offset+size], 'little')


class SourceRoot:
    """Same 512-way node and contiguous-sector rule as native_block.inc.

    Metadata only, except an explicit nonzero test on actual in-place rewrites.
    Unsupported layouts and missing bindings never produce an eligible page.
    """
    def __init__(self, directory, bindings):
        root = json.loads((directory / 'root.json').read_bytes())
        self.level, self.entry = root['level'], root['entry']
        self.bindings = {r['slot']: r for r in bindings if r['kind'] == 0}
        self.files = ExitStack()
        self.fd = {}
        self.block = lru_cache(maxsize=512)(self._block)
        self.node = lru_cache(maxsize=512)(self._node)
        self.inode = lru_cache(maxsize=4096)(self._inode)
        try:
            for name in ('nodes', 'sources'):
                for slot, item in enumerate(root[name]):
                    if item is None:
                        continue
                    p = Path(item['path'])
                    if p.parent != directory or p.stat().st_size != item['bytes']:
                        raise ValueError('source outside published directory or changed length')
                    f = self.files.enter_context(p.open('rb', buffering=0))
                    self.fd[name, slot] = f.fileno()
            sb = self.block(0)[1024:]
            self.ipg, self.isize = integer(sb, 40), integer(sb, 88, 2)
            self.dsize = max(32, integer(sb, 254, 2))
            if (integer(sb, 56, 2) != 0xef53 or integer(sb, 24) != 2 or
                    integer(sb, 96) & 0x10 or not self.ipg or self.dsize not in (32, 64)
                    or self.isize not in (128, 256, 512)):
                raise ValueError('diagnostic requires ext4 4K without meta_bg')
        except Exception:
            self.close()
            raise

    def close(self):
        self.files.close()
        for cache in (self.node, self.block, self.inode):
            cache.cache_clear()

    def _node(self, slot, index):
        return os.pread(self.fd['nodes', slot], PAGE, index * PAGE)

    def sector(self, sector):
        level, entry = self.level, self.entry
        while entry >> 62 == 2:
            level -= 1
            node = self.node((entry >> 54) & 255, entry & MASK)
            entry, = unpack_from('<Q', node, 8 * ((sector >> (9 * level)) & 511))
        if entry >> 62 == 1:
            return (entry >> 54) & 255, ((entry & MASK) + (sector & ((1 << (9 * level)) - 1))) * 512

    def _block(self, index):
        result = bytearray()
        for n in range(8):
            pos = self.sector(index * 8 + n)
            result.extend(os.pread(self.fd['sources', pos[0]], 512, pos[1]) if pos else bytes(512))
        if len(result) != PAGE:
            raise ValueError('short ext4 metadata read')
        return bytes(result)

    def _inode(self, ino, generation):
        group, index = divmod(ino - 1, self.ipg)
        block, off = divmod(group * self.dsize, PAGE)
        desc = self.block(1 + block)[off:off+self.dsize]
        table = integer(desc, 8) | (integer(desc, 40) << 32)
        block, off = divmod(index * self.isize, PAGE)
        row = self.block(table + block)[off:off+self.isize]
        flags = integer(row, 32)
        if (integer(row, 100) != generation or integer(row, 0, 2) >> 12 != 8
                or not integer(row, 26, 2) or not flags & 0x80000 or flags & (0x800 | 0x10000000)):
            return 0, []
        return integer(row, 4) | (integer(row, 108) << 32), self.extents(row[40:100], 6)

    def extents(self, raw, limit):
        magic, entries, _, depth = unpack_from('<4H', raw)
        if magic != 0xf30a or depth >= limit or (entries + 1) * 12 > len(raw):
            raise ValueError('invalid ext4 extent header')
        spans = []
        for n in range(1, entries + 1):
            offset = n * 12
            if depth:
                child = integer(raw, offset+4) | integer(raw, offset+8, 2) << 32
                spans.extend(self.extents(self.block(child), depth))
            else:
                index, count, hi, lo = unpack_from('<IHHI', raw, offset)
                if count <= 32768:  # unwritten extents are ineligible
                    spans.append((index, count, lo + (hi << 32)))
        return spans

    def resolve(self, key, *, nonzero=False):
        ino, generation, page = key
        size, spans = self.inode(ino, generation)
        where = bisect_right(spans, (page + 1,)) - 1
        if where < 0 or page >= size // PAGE:
            return None
        first, count, block = spans[where]
        if page >= first + count:
            return None
        sector = 8 * (block + page - first)
        start = self.sector(sector)
        if not start or not start[0] or start[1] % PAGE:
            return None
        slot, offset = start
        if not all(self.sector(sector+n) == (slot, offset+512*n) for n in range(1, 8)):
            return None
        row = self.bindings[slot]
        if offset + PAGE > row['length']:
            raise ValueError('incremental page exceeds immutable binding')
        if nonzero and not any(os.pread(self.fd['sources', slot], PAGE, offset)):
            return None
        return *row['identity'], offset, row['binding'], row['generation']
