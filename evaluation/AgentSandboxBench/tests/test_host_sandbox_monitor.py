import json
from pathlib import Path
import tempfile
import unittest

from evaluation.AgentSandboxBench.scripts.host_sandbox_monitor import (
    CgroupDirectBinding, CgroupMonitor, _pressure_us,
)


class PressureTests(unittest.TestCase):
    def test_local_cumulative_pressure_on_light_samples_and_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            group = root / 'owned'
            group.mkdir()
            binding = CgroupDirectBinding(group, root, proc_root=root, cgroup_root=root)
            (root / 'io.pressure').write_text('some total=9999\n')
            (group / 'cpu.stat').write_text('usage_usec 7\nuser_usec 4\nsystem_usec 3\n')
            (group / 'memory.current').write_text('4096')
            (group / 'memory.peak').write_text('8192')
            (group / 'memory.stat').write_text('anon 4096\n')
            (group / 'io.stat').write_text('8:0 rbytes=4\n')
            output = root / 'monitor'
            monitor = CgroupMonitor(binding, output, interval=60)
            try:
                (group / 'io.pressure').write_text(
                    'some avg10=0.00 avg60=1.12 avg300=0.03 total=7654321\nfull total=0\n')
                (group / 'cpu.pressure').write_text('full total=1 avg10=0.00\nsome\ttotal=10\n')
                monitor.sample()
                self.assertFalse((output / 'host-timeseries.jsonl').exists())
                (group / 'io.pressure').unlink()
                (group / 'cpu.pressure').write_text('some total=35\n')
                (group / 'io.stat').write_text('8:0 rbytes=12\n')
            finally:
                summary = monitor.stop()
            start, middle, end = map(json.loads, (output / 'host-timeseries.jsonl').read_text().splitlines())
            self.assertNotIn('pressure_us', start)
            self.assertEqual(middle['pressure_us'],
                             {'io': {'some': 7654321, 'full': 0}, 'cpu': {'some': 10, 'full': 1}})
            self.assertEqual(end['pressure_us'], {'cpu': {'some': 35}})
            self.assertNotIn('io_stat', middle)
            self.assertEqual(summary['io_delta'], {'rbytes': 8})
            self.assertEqual(summary['memory_peak_bytes'], 8192)

    def test_unusable_totals_do_not_invent_zero_or_hide_valid_counters(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            (group / 'cpu.pressure').write_bytes(
                b'\nunknown total=1\nsome avg10=1.0\nfull total=4 total=5\nsome total=\xff\n')
            (group / 'io.pressure').write_text(
                'some total=-1\nsome total=18446744073709551616\nfull total=42\n')
            self.assertEqual(_pressure_us(group), {'io': {'full': 42}})
