import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    'compare_kcsan', Path(__file__).resolve().parents[1] / 'functional/compare_kcsan.py')
comparison = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comparison)


class KcsanReportsTests(unittest.TestCase):
    def test_stackless_boot_report_is_preserved_as_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'guest.log'
            log.write_text('''[ 0.66] BUG: KCSAN: data-race in wq_worker_tick / wq_worker_tick
[ 0.66] write to 0xff11000004e01cd8 of 8 bytes by interrupt on cpu 5:
[ 0.66] read to 0xff11000004e01cd8 of 8 bytes by interrupt on cpu 4:
[ 0.66] ==================================================================
[ 2.00] BUG: KCSAN: data-race in reader / writer
[ 2.00] read to 0xff11000004e01cd8 of 4 bytes by task 1 on cpu 0:
[ 2.00]  reader+0x1/0x10
[ 2.00] write to 0xff11000004e01cd8 of 4 bytes by task 2 on cpu 1:
[ 2.00]  writer+0x2/0x20
[ 2.00] ==================================================================
''')
            boot, complete = comparison.reports(log)
            self.assertFalse(boot['complete_access_sites'])
            self.assertEqual(len(boot['accesses']), 2)
            self.assertTrue(complete['complete_access_sites'])
            self.assertEqual(comparison.site_key(complete), [
                ('read', False, 4, 'reader+0x1/0x10'),
                ('write', False, 4, 'writer+0x2/0x20')])
