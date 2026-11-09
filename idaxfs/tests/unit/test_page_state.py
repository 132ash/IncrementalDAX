"""Page-table diagnostics distinguish residency from PFN identity."""
import importlib.util
from pathlib import Path
import unittest

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
spec = importlib.util.spec_from_file_location('page_state', ROOT / 'benchmarks/support/page_state.py')
page_state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(page_state)


class PageStateTests(unittest.TestCase):
    def test_resident_changed_missing_and_new_pages(self):
        p = page_state.PRESENT
        before = [p | 11, p | 12, p | 13, 0, 0]
        after = [p | 11 | (1 << 55), p | 22, 0, p | 14, 0]
        result = page_state.compare(before, after, {1, 2})
        self.assertEqual({k: v for k, v in result.items() if not isinstance(v, dict)},
            dict(pages=5, present_before=3, present_after=3, retained_pfns=1,
                 changed_pfns=1, missing_after=2, newly_present=1))
        self.assertEqual(result['changed_range']['changed_pfns'], 1)
        self.assertEqual(result['changed_range']['missing_after'], 1)
        self.assertEqual(result['unchanged_range']['retained_pfns'], 1)
        self.assertEqual(result['unchanged_range']['newly_present'], 1)

    def test_invalid_lengths_and_ranges_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'length changed'):
            page_state.compare([0], [])
        for changed in ({-1}, {1}, {True}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'outside mapping'):
                page_state.compare([0], [0], changed)

    def test_empty_mapping(self):
        result = page_state.compare([], [], set())
        self.assertTrue(all(v == 0 for k, v in result.items() if not isinstance(v, dict)))
        self.assertEqual(result['changed_range'], result['unchanged_range'])


if __name__ == '__main__':
    unittest.main()
