"""Versioned little-endian receipt and INSTALL frame, shared with the C helper."""
from array import array
import sys

MAGIC = 0x31464F4841584449  # IDAXHOF1


def encode_receipts(receipts):
    words = array('Q')
    for r in receipts:
        logical, offset = (r['logical'], r['offset']) if isinstance(r, dict) else r
        words.extend((logical, offset if offset is not None else (1 << 64) - 1))
    if sys.byteorder != 'little':
        words.byteswap()
    return words.tobytes()


def encode(delta, receipts):
    payload = receipts if isinstance(receipts, bytes) else encode_receipts(receipts)
    header = array('Q', [MAGIC, delta['generation'], delta['length'],
                        delta['sealed_layer'], len(payload) // 16, len(delta['extents'])])
    words = array('Q')
    for e in delta['extents']:
        words.extend(e[k] for k in ('logical', 'offset', 'length', 'binding', 'generation')) if isinstance(e, dict) else words.extend(e)
    if sys.byteorder != 'little':
        header.byteswap()
        words.byteswap()
    return header.tobytes() + payload + words.tobytes()
