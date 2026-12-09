import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from host_sandbox_monitor import cpu_snapshot,cpu_delta


class CpuTests(unittest.TestCase):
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
