import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from host_sandbox_monitor import CgroupMonitor,cpu_snapshot,cpu_delta


class CpuTests(unittest.TestCase):
    def test_long_and_short_runs_preserve_samples_and_integrate_across_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            group = root/'group'
            group.mkdir()
            binding = SimpleNamespace(cgroup=group, proc_root=root)
            def update(i):
                (group/'memory.current').write_text(str(i * 2**30))
                (group/'memory.peak').write_text(str(i * 2**30))
                (group/'memory.stat').write_text(f'anon {10-i}\npgmajfault {i}\n')
                (group/'io.stat').write_text(f'8:0 rbytes={i} wbytes={2*i}\n')
                (group/'cpu.stat').write_text(f'usage_usec {i*3}\nuser_usec {i}\nsystem_usec {i*2}\n')
            expected = None
            for size in (8192, 2, 4):
                path = root/str(size)
                ticks = [i*10**9 for i in range(6) for _ in range(2)]
                with patch.object(CgroupMonitor, 'batch_size', size), \
                        patch('host_sandbox_monitor.time.monotonic_ns', side_effect=ticks):
                    update(0)
                    monitor = CgroupMonitor(binding, path, interval=60)
                    for i in range(1, 5):
                        update(i)
                        monitor.sample()
                        self.assertLess(len(monitor.samples), size)
                    series = path/'host-timeseries.jsonl'
                    self.assertEqual(series.exists(), size < 6)
                    update(5)
                    result = monitor.stop()
                rows = list(map(json.loads,series.read_text().splitlines()))
                self.assertEqual([r['monotonic_ns'] for r in rows], ticks[::2])
                self.assertEqual(result['samples'], 6)
                self.assertEqual(result['memory_gib_seconds'], 12.5)
                self.assertEqual(result['anon_peak_bytes'], 10)
                self.assertEqual(result['host_total_cpu']['usage_usec'], 15)
                self.assertEqual(result['io_delta'], dict(rbytes=5,wbytes=10))
                self.assertEqual(result['major_faults'], 5)
                if expected is None:
                    expected = result, rows
                self.assertEqual((result, rows), expected)

    def test_cgroup_and_global_ksmd_are_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);cg=root/'cg';cg.mkdir();proc=root/'proc';proc.mkdir()
            (cg/'cgroup.procs').write_text('1 2 3')
            def update(ticks,usage):
                (cg/'cpu.stat').write_text(f'usage_usec {usage}\nuser_usec {usage//2}\nsystem_usec {usage//2}\n')
                for pid,comm in enumerate(('firecracker','server','idax-native','ksmd'),1):
                    p=proc/str(pid);p.mkdir(exist_ok=True);(p/'comm').write_text(comm)
                    fields=['0']*20;fields[11]=str(ticks);fields[19]='1'
                    (p/'stat').write_text(f'{pid} ({comm}) '+' '.join(fields))
            update(10,1000000);before=cpu_snapshot(cg,proc,include_ksmd=True)
            update(15,1800000);after=cpu_snapshot(cg,proc,include_ksmd=True)
            result=cpu_delta(before,after)
            self.assertEqual(result['usage_usec'],800000+5e6/after['clock_ticks'])
            self.assertTrue(result['complete'])
            self.assertGreater(result['components_usec']['broker'],0)
            update(15,0)
            with self.assertRaises(ValueError):cpu_delta(before,cpu_snapshot(cg,proc))
