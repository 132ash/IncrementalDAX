"""Check ablation-specific timing and reward rules without a VM or a model."""
import json

import pytest

from evaluation.ablation.plan import schedule
from evaluation.ablation.run import verify_resume
from evaluation.rollout.backends import DROP, IDAX, STATIC, UPSTREAM, get_profile
from evaluation.rollout.events import load_campaign
from evaluation.rollout.replay import Replay
from evaluation.rollout.tests.test_dag_replay import PATHS, record_group
from evaluation.rollout.tests.test_guest_drop import Runtime, run
from evaluation.rollout.vm.target import service_environment


def test_offline_plan_counts_and_service_profiles(tmp_path):
    plan = schedule()
    assert [8 * sum(int(r[k]) for r in plan) for k in ('starts', 'snapshots', 'forks', 'tools')] == [
        144, 96, 144, 3920]
    assert get_profile(DROP) == dict(get_profile(UPSTREAM), name=DROP)
    full = get_profile(IDAX)
    static = get_profile(STATIC)
    assert static == dict(full, name=STATIC, env=dict(full['env'], IDAX_INCREMENTAL_SEAL='off'))
    env = service_environment(static, 1234, 'dummy', tmp_path, tmp_path)
    assert {k: v for k, v in env.items() if k.startswith('IDAX_')} == dict(static['env'], IDAX_IMAGE_GC='on')


@pytest.mark.parametrize('code,status', [(1, 'PASS'), (126, 'FAIL')])
def test_observe_actual_task_failure_and_measure_first_restored_tool(tmp_path, code, status):
    class Backend(Runtime):
        samples = 0

        def root_io(self, sid):
            self.samples += 1
            return dict(diskseq=self.sandbox_ids[sid], read_sectors=self.samples, write_sectors=0)

        async def exec(self, sid, step):
            result = await super().exec(sid, step)
            if step['command'] == PATHS[1]:
                result['exit_code'] = code
            return result

    backend = Backend(backend=UPSTREAM, bpo=True)
    campaign = load_campaign(record_group(tmp_path, bpo=True))
    receipt = run(Replay(backend, campaign, wait='zero', measure_rewards=True))
    assert receipt['status'] == status
    assert receipt['successful_rollouts'] == 2
    assert not backend.live and not backend.snapshots
    assert backend.samples == 6
    for branch in PATHS[1:]:
        tools = [e for e in receipt['events'] if e['kind'] == 'TOOL' and e['branch_id'] == branch[-1]]
        assert tools[0]['root_io_before']['diskseq'] == tools[0]['root_io_after']['diskseq']
        assert not any('root_io_before' in e for e in tools[1:])


def test_resume_rejects_out_of_order_attempt(tmp_path):
    cases = [dict(sequence=1), dict(sequence=2)]
    attempt = dict(case=cases[1], attempt=1, status='PASS')
    (tmp_path / 'matrix.json').write_text(json.dumps(dict(cases=cases, attempts=[attempt])))
    with pytest.raises(ValueError, match='attempt order'):
        verify_resume(tmp_path, cases, set())
