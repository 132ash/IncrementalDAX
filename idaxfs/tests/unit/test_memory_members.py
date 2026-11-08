import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'linux/qemu'))
from memory_members import MemberIndex, encode, decode, ranges, BLOCK, FULL, PAGE


class MemoryMembersTests(unittest.TestCase):
    def test_contiguous_tail_and_frozen_dirty_description(self):
        guest, host = MemberIndex(2, 1 << 30), MemberIndex(2, 1 << 30)
        first = [(n * BLOCK, FULL, FULL) for n in range(1000)]
        frame = guest.observe(first, 64000)
        added = host.apply(frame)
        self.assertEqual(ranges(added), [[0, 64000 * PAGE]])
        final = first + [(n * BLOCK, FULL, FULL) for n in range(1000, 1024)]
        frame = guest.observe(final, 65536, frozen=True)
        added = host.apply(frame)
        self.assertEqual(ranges(added), [[64000 * PAGE, 1536 * PAGE]])
        self.assertEqual(host.apply(copy.deepcopy(frame)), added)
        self.assertEqual(host.members, guest.members)
        self.assertEqual(ranges(decode(frame['dirty'], 1 << 30)), [[0, 256 << 20]])
        self.assertLess(len(json.dumps(dict(name='CMP_PREPARED', value=frame))), 16384)
        unchanged = guest.observe([(n * BLOCK, FULL, 0) for n in range(1024)], 65536, frozen=True)
        self.assertEqual(host.apply(unchanged), {})
        self.assertEqual(host.revision, 65536)

    def test_fragmented_members_ranges_and_slots(self):
        masks = {0: 0b10101, BLOCK: FULL, 3 * BLOCK: 0b111100, 7 * BLOCK: 1 << 63}
        encoded = encode(masks)
        self.assertEqual(decode(encoded, 8 * BLOCK), masks)
        index = MemberIndex(7, 8 * BLOCK)
        frame = index.observe([(p, m, m & 0x55) for p, m in masks.items()], 72, frozen=True)
        binding = dict(offset=123 * PAGE, index=5, generation=19, layer=8)
        staged = index.stage_frame(binding, masks, 3)
        expanded = [p for r in staged['ranges'] for p in range(r[0], r[0] + r[2], PAGE)]
        expected = [p + bit * PAGE for p, m in masks.items() for bit in range(64) if m & (1 << bit)]
        self.assertEqual(expanded, expected)
        for logical, offset, length, slot, generation, physical in staged['ranges']:
            self.assertEqual((offset, slot, generation, physical),
                             (binding['offset'] + logical, 5, 19, logical))
        self.assertEqual(decode(frame['added'], 8 * BLOCK), masks)

    def test_identity_revision_and_invalid_descriptions(self):
        index = MemberIndex(2, 8 * BLOCK)
        frame = index.observe([(0, 3, 1)], 2)
        for changes in (dict(generation=3), dict(from_revision=1), dict(revision=5),
                        dict(added=dict(ranges=[[0, PAGE]], blocks=[])),
                        dict(dirty=dict(ranges=[[4 * PAGE, PAGE]], blocks=[]))):
            with self.assertRaises(ValueError):
                index.apply(dict(frame, **changes))
        with self.assertRaises(ValueError):
            index.observe([(0, 1, 0)], 1)
        for value in (dict(ranges=[[0, 2 * PAGE]], blocks=[[0, 1]]),
                      dict(ranges=[[1, PAGE]], blocks=[]),
                      dict(ranges=[], blocks=[[0, 1 << 64]])):
            with self.assertRaises(ValueError):
                decode(value, 8 * BLOCK)


if __name__ == '__main__':
    unittest.main()
