from pathlib import Path
import os
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from host_density import MemoryCap


class DensityTests(unittest.TestCase):
    def test_owned_cap_restores_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);group=root/'owned';group.mkdir()
            for key,value in {'memory.max':'max','memory.swap.max':'1024','memory.events':'oom_kill 0\noom 0\n'}.items():(group/key).write_text(value)
            with self.assertRaises(RuntimeError):
                with MemoryCap(group,2,disable_swap=True,cgroup_root=root) as cap:
                    self.assertEqual((group/'memory.max').read_text().strip(),str(2*2**30))
                    (group/'memory.events').write_text('oom_kill 1\noom 1\n');self.assertEqual(cap.events_delta()['oom_kill'],1)
                    raise RuntimeError('injected')
            self.assertEqual((group/'memory.max').read_text(),'max');self.assertEqual((group/'memory.swap.max').read_text(),'1024')
            page=os.sysconf('SC_PAGE_SIZE')
            (group/'memory.pressure').write_text('some avg10=0.01 total=1200\nfull avg10=0.00 total=100\n')
            (group/'memory.stat').write_text('anon 888\npgscan 200\n')
            with MemoryCap(group,3.2,cgroup_root=root) as cap:
                (group/'memory.pressure').write_text('some avg10=0.01 total=1400\nfull avg10=0.00 total=110\n')
                (group/'memory.stat').write_text('anon 999\npgscan 303\n')
                self.assertEqual(cap.counter_deltas(),dict(some_us=200,full_us=10,pgscan=103))
                self.assertEqual(cap.bytes,int(3.2*2**30)//page*page)
                self.assertEqual((group/'memory.max').read_text().strip(),str(cap.bytes))
            with self.assertRaises(ValueError):MemoryCap(group,1/2**30,cgroup_root=root)
            with self.assertRaises(ValueError):MemoryCap(root,1,cgroup_root=root)
