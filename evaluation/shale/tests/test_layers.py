"""Non-VM regression tests for overlay composition, source validation and pair gating."""
from pathlib import Path
from struct import pack, pack_into
from tempfile import TemporaryDirectory
import unittest

from evaluation.shale.src.image import mappings
from evaluation.shale.src.index import PAGE, seal


class Overlay(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.d = Path(temp.name)

    def test_sparse_prefault_does_not_override_neighbor(self):
        base = self.d / 'base.raw'
        with base.open('wb') as f:
            f.write(b'B' * PAGE * 2)
            f.truncate(PAGE * 3)
        seal(self.d / 'base', base)
        self.assertEqual((self.d / 'base/index.bin').read_bytes(), bytes([1,1,0]))
        upper = self.d / 'upper.raw'
        # First zero page is explicitly dirty. The second is an extra allocated
        # page that still belongs to the old layer. The third used to be a hole.
        upper.write_bytes(bytes(2 * PAGE) + b'X' * PAGE)
        (self.d / 'private.bin').write_bytes(bytes([1,0,0]))
        self.assertEqual(seal(self.d / 'next', upper, self.d / 'base'), 2)
        self.assertEqual((self.d / 'next/index.bin').read_bytes(), bytes([2,1,2]))

    def test_missing_private_page(self):
        base = self.d / 'base.raw'
        base.write_bytes(b'B' * PAGE)
        seal(self.d / 'base', base)
        upper = self.d / 'upper.raw'
        with upper.open('wb') as f:
            f.truncate(PAGE)
        (self.d / 'private.bin').write_bytes(bytes([1]))
        with self.assertRaisesRegex(ValueError, 'persisted'):
            seal(self.d / 'next', upper, self.d / 'base')

    def test_lsmt_ranges(self):
        header = bytearray(PAGE)
        pack_into('<Q', header, 0, 0x20100544D534C)
        pack_into('<QQQ', header, 32, PAGE, 0, PAGE * 2)
        record = pack('<QQ', 8 | 8 << 50, 8)
        self.assertEqual(list(mappings(header + record, PAGE * 2, PAGE * 2)), [(PAGE, PAGE, PAGE)])
        for bad in (record * 2, pack('<QQ', 1 << 50, 8), pack('<QQ', 8 << 50, 8 | 1 << 55)):
            with self.assertRaises(ValueError):
                list(mappings(header + bad, PAGE * 2, PAGE * 2))
