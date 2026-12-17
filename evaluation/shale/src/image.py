"""Decode the page-aligned data spans of a sparse OverlayBD base."""
from struct import iter_unpack, unpack_from
from evaluation.shale.src.index import PAGE


def mappings(index, size, data_size):
    if (len(index) < PAGE or len(index) % 16 or unpack_from('<Q', index)[0] != 0x20100544D534C
            or unpack_from('<QQQ', index, 32) != (PAGE, 0, size)):
        raise ValueError('expected a hybrid LSMT base index')
    end = 0
    for lo, hi in iter_unpack('<QQ', index[PAGE:]):
        pos = (lo & ((1 << 50) - 1)) * 512
        length = (lo >> 50) * 512
        offset = (hi & ((1 << 55) - 1)) * 512
        if (hi >> 55 or any(n % PAGE for n in (pos, length, offset)) or pos < end or not length
                or offset < PAGE or offset + length > data_size or pos + length > size):
            raise ValueError('overlap, tag, zero record or invalid range in base')
        end = pos + length
        yield pos, offset, length
