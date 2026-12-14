import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from host_sandbox_monitor import Binding, CgroupDirectBinding


class BindingTests(unittest.TestCase):
    def test_direct_resolution_and_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); cg = root/'cgroup'; proc = root/'proc'; group = cg/'owned'
            group.mkdir(parents=True); (group/'cgroup.procs').write_text('41\n42\n')
            (proc/'sys/kernel/random').mkdir(parents=True)
            (proc/'sys/kernel/random/boot_id').write_text('boot')
            for pid, owner in ((41, 'owned'), (42, 'other')):
                p = proc/str(pid); p.mkdir()
                (p/'cgroup').write_text('0::/'+owner+'\n')
                (p/'comm').write_text('firecracker\n')
                (p/'cmdline').write_bytes(b'firecracker\0--api-sock\0/tmp/api.sock\0')
                (p/'stat').write_text(str(pid)+' (firecracker) '+' '.join(['0']*20))
            with patch('host_sandbox_monitor.sandbox_id', return_value='vm'), patch('host_sandbox_monitor.subprocess.check_output', side_effect=AssertionError('Docker used')):
                binding = Binding.from_target({'cgroup_path':'/owned','service_pid':41}, root, proc_root=proc, cgroup_root=cg)
                self.assertEqual(binding.resolve('vm')['pid'], 41)
            for path in ('/', '../owned', str(cg)):
                with self.assertRaises(ValueError):CgroupDirectBinding(path, root, proc_root=proc, cgroup_root=cg)
            with self.assertRaises(ValueError):CgroupDirectBinding('/owned', root, 42, proc, cg)
