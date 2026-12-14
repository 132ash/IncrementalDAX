from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from host_density import MemoryCap,parse_counts,saturation


class DensityTests(unittest.IsolatedAsyncioTestCase):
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
            with self.assertRaises(ValueError):MemoryCap(root,1,cgroup_root=root)
        with self.assertRaises(ValueError):parse_counts('1,8,4')

    async def test_oom_sla_and_lower_bounds_are_observed(self):
        seen=[]
        async def runner(count):
            seen.append(count)
            return dict(status='PASS',memory_events={'oom_kill':int(count==8)},elapsed_ns=10**9,completed_rollouts=count,
                        tools=[dict(result={'tool_wall_ns':count*10**8})],observations=[{'total_host_pfn_bytes':count*2**20}])
        result=await saturation('1,4,8,16',runner,memory_cap_gib=2)
        self.assertEqual(seen,[1,4,8]);self.assertEqual(result['max_oom_free_concurrency'],4)
        self.assertTrue(result['saturation_observed']);self.assertEqual(result['rows'][1]['marginal_pfn_mib_per_vm'],1)
        result=await saturation([1,4],runner,memory_cap_gib=2,sla_seconds=.2)
        self.assertEqual(result['stop_reason'],'p99_sla');self.assertEqual(result['max_sla_concurrency'],1)
        result=await saturation([1,4],runner,memory_cap_gib=2)
        self.assertTrue(result['density_is_lower_bound'])
