"""Parse committed RAM layers for the held-page audit."""
from struct import unpack_from
from evaluation.workloads.runner.events import check
PAGE = 4096


def memory_index(mem):
    """Map RAM page numbers to payload pages. Segment lengths use 512 B sectors."""
    return _memory_layout(mem)[0]


def _memory_layout(mem, *, memory_mib=8192):
    """Keep sparse ZERO overrides separate from both inherited holes and stored zeros."""
    trailer = len(mem) - PAGE
    check(mem[:8] == mem[trailer:trailer+8] == b'LSMT\0\1\2\0', 'expected LSMT header/trailer')
    offset, count, size = unpack_from('<QQQ', mem, trailer + 32)
    check(memory_mib in (8192, 16384) and size == memory_mib << 20
          and offset + 16*count == trailer and offset % PAGE == 0, 'wrong RAM layer')
    pages = {}
    previous_end = 0
    written = 0
    zero_sectors = 0
    zero_end = 0
    for pos in range(offset, trailer, 16):
        lo, hi = unpack_from('<QQ', mem, pos)
        start, length = lo & ((1 << 50) - 1), lo >> 50
        if start == (1 << 50) - 1 and not length:
            continue
        end = start + length
        check(previous_end <= start < end <= size//512, 'invalid RAM segment')
        previous_end = end
        if hi & (1 << 55):  # Explicit ZERO record, no bytes stored.
            # Adjacent extents may divide a page. Disjoint fragments in
            # different pages must never add up to a reported ZERO page.
            check(start == zero_end or (start % 8 == 0 and zero_end % 8 == 0), 'partial ZERO page')
            zero_end = end
            zero_sectors += length
            continue
        physical = hi & ((1 << 55) - 1)
        check(physical % 8 == start % 8 and 8 <= physical < physical + length <= offset//512,
              'bad RAM payload offset')
        written += length * 512
        # LSMT can split a page across adjacent 16,383-sector extents.
        for page in range(start//8, (end+7)//8):
            sector_page = physical//8 + page - start//8
            check(pages.setdefault(page, sector_page) == sector_page, 'split page not contiguous')
    check(written == offset - PAGE == len(pages)*PAGE and len(set(pages.values())) == len(pages),
          'RAM payload is not dense')
    check(zero_end % 8 == 0 and zero_sectors % 8 == 0, 'partial ZERO page')
    return pages, zero_sectors // 8
