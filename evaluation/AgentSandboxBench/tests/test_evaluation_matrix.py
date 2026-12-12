import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from run_evaluation_matrix import planned_cases,execute_matrix,statistics_of,branch_tree
from evaluation_runtime import service_config,toml_text
from evaluation.rollout.backends import IDAX, MAIN_BACKENDS, UPSTREAM
from evaluation.rollout.events import load_campaign
from evaluation.rollout.matrix import campaign_cases
import tomllib


class MatrixTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_recovers_only_a_completed_cleanup_receipt(self):
        from run_evaluation_matrix import matrix_fingerprint
        cases=planned_cases(['idax-full'],['task'],['cold-grpo'],1)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);directory=root/'attempt-0001';directory.mkdir()
            state=dict(fingerprint=matrix_fingerprint(cases,{}),cases=cases,attempts=[dict(case=cases[0],attempt=1,status='RUNNING')])
            (root/'matrix.json').write_text(json.dumps(state))
            async def never(*_):raise AssertionError('completed attempt was repeated')
            with self.assertRaises(ValueError):await execute_matrix(cases,root,never,resume=True)
            (directory/'result.json').write_text(json.dumps(dict(status='PASS',service_cleanup={'verified':True})))
            recovered=await execute_matrix(cases,root,never,resume=True)
            self.assertEqual(recovered['status'],'PASS');self.assertTrue(recovered['attempts'][0]['recovered_from_result'])

    async def test_reverse_resume_and_failed_samples(self):
        smoke = Path(__file__).resolve().parents[2] / 'workloads/campaigns/offline-smoke/campaign.json'
        meta, _ = load_campaign(smoke)
        targets = {name: dict(build_id=name) for name in MAIN_BACKENDS}
        cases = campaign_cases(meta, MAIN_BACKENDS, 3, targets=targets, host={'kernel': 'test'})
        self.assertEqual([r['backend'] for r in cases], [UPSTREAM, IDAX, IDAX, UPSTREAM, UPSTREAM, IDAX])
        with tempfile.TemporaryDirectory() as tmp:
            async def passed(case, path):
                native = case['backend'] == IDAX
                return dict(case, body_direct_io=native, durable_flush=native,
                            effective=dict(lower_direct_io=native, upper_direct_io=native, damon=not native), status='PASS', trace_version=2, run_id=case['case_id'], elapsed_ns=10**9,
                            expected_rollouts=1, completed_rollouts=1, verified_rollouts=0, successful_rollouts=0,
                            replay_equivalent=True, infra_status='ok', service_cleanup=dict(verified=True))

            async def fail_second(case, path):
                result = await passed(case, path)
                if case == cases[1]:
                    result['status'] = 'FAIL'
                return result

            state = await execute_matrix(cases, tmp, fail_second, context={'pin': 'fixed'})
            self.assertEqual(state['status'], 'FAIL')
            self.assertEqual(len(state['attempts']), 6)
            with self.assertRaises(ValueError):await execute_matrix(cases,tmp,passed,context={'pin':'changed'},resume=True)
            with self.assertRaises(ValueError):await execute_matrix(cases,tmp,passed,context={'pin':'fixed'},resume=True)
            state=await execute_matrix(cases,tmp,passed,context={'pin':'fixed'},resume=True,retry_failed=True)
            self.assertEqual(state['status'],'PASS');self.assertEqual(len(state['attempts']),7)
            self.assertEqual(sum(a['status']=='FAIL' for a in state['attempts']),1)
            self.assertEqual(sum(s['accepted_rounds'] for s in state['summary']),6)

    def test_statistics_and_actual_divergence(self):
        value=statistics_of([1,2,3,4,5]);self.assertEqual(value['median'],3);self.assertEqual(value['iqr'],2)
        self.assertAlmostEqual(value['p99'],4.96)
        step=lambda name:dict(id=name,command=name)
        nodes=branch_tree({'a':[step('prefix'),step('a')],'b':[step('prefix'),step('b')]})
        self.assertEqual(len(nodes),3);self.assertEqual(nodes[0]['steps'][0]['id'],'prefix')

    def test_service_configuration_is_local_and_profile_driven(self):
        from backend_profiles import get_profile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'config').mkdir();(root/'config/tools-version').write_text('version')
            target=dict(idax_root=str(root));kernel=dict(guest_kernel_path='/pinned/vmlinux')
            with self.assertRaisesRegex(ValueError, 'manifest'):
                service_config(target,get_profile(UPSTREAM),kernel,root/'run')
            value=service_config(target,get_profile(IDAX),kernel,root/'run')
            self.assertEqual(tomllib.loads(toml_text(value)),value)
            self.assertIn('damon_reclaim.enabled=N',value['firecracker']['boot_args'])
            self.assertEqual(value['kernel']['image_path'],'/pinned/vmlinux')
            self.assertFalse(value['pool']['firecracker']['enabled'])
            profile=get_profile('idax-full');profile['env']['IDAX_SHORT_READ_MAX']='262144'
            value=service_config(target,profile,kernel,root/'run')
            self.assertIn('native_cache.short_read=1 native_cache.short_read_max=262144',value['firecracker']['boot_args'])
