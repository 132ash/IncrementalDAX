from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from run_sensitivity_and_isolation import PARAMETERS,sensitivity_cases,convergence_series,isolation_plan,isolation_summary


class SensitivityTests(unittest.IsolatedAsyncioTestCase):
    def test_smoke_values_preserve_the_frozen_axis_and_alternating_order(self):
        name='IDAX_RESTORE_PREFAULT_BYTES'
        cases=sensitivity_cases('task',2,parameters=[name],values=[0,131072])
        self.assertEqual([c['env'][name] for c in cases],['0','131072','131072','0'])
        for values in ([],[0,0],[123]):
            with self.assertRaises(ValueError):sensitivity_cases('task',parameters=[name],values=values)
        with self.assertRaises(ValueError):sensitivity_cases('task',values=[0])

    def test_one_factor_at_a_time_and_isolation(self):
        cases=sensitivity_cases('task',2)
        self.assertEqual(len(cases),2*sum(map(len,PARAMETERS.values())))
        self.assertTrue(all(len(c['env'])==1 for c in cases))
        self.assertEqual(cases[0]['env'],cases[-1]['env'])
        workload=dict(steps=[{'id':'setup'},{'id':'normal'}],setup_checkpoint_step=1)
        plan=isolation_plan(workload,2,noise_steps=[{'id':'noise'}])
        self.assertEqual(sum(s[-1]['id']=='noise' for s in plan['branch_steps']),2)
        result=isolation_summary(dict(status='PASS',tools=[dict(lane=f'branch-{i}',result={'tool_wall_ns':100 if i<2 else 2}) for i in range(8)]),2)
        self.assertEqual(result['latency_seconds']['p99'],2e-9);self.assertEqual(result['cdf'][-1]['probability'],1)

    async def test_exact_convergence_schedule_without_real_sleep(self):
        now=[0.0]
        async def sleep(delay):now[0]+=delay
        def sample():return dict(memory_current=1000-now[0],ksmd_cpu_usec=now[0]*100000,pages_sharing=now[0])
        rows=await convergence_series(sample,sleep=sleep,clock=lambda:now[0])
        self.assertEqual(len(rows),121);self.assertEqual(rows[-1]['t_seconds'],120)
        self.assertEqual(rows[-1]['ksmd_cpu_percent'],10)
