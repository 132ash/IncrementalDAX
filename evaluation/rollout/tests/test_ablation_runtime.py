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


@pytest.mark.parametrize('backend', [UPSTREAM, STATIC, IDAX])
def test_hf_preparation_keeps_conversion_without_rollout_accounting(tmp_path, backend):
    from types import SimpleNamespace
    from evaluation.ablation.hf_cases import preparation_target
    from evaluation.rollout.backends import ablation_policy
    from evaluation.rollout.runtime import AgentEnvRuntime, load_asb_runtime

    runtime = load_asb_runtime()
    from prepared_image_cache import cache_key
    target = dict(idax_root=str(tmp_path), backend=backend, artifacts={'server': __file__},
                  require_prepared=True, hf_counters=True, batch='screen', build_id='locked',
                  a_damon=True, a_direct_io=True, **ablation_policy(backend, fair=True))
    profile = get_profile(backend, fair=True)
    workload = dict(spec=dict(task_id='hf-model-inference', memory_mib=8192,
                              image=dict(reference='local/hf@sha256:' + 'a' * 64)))
    prep = preparation_target(target)
    session = SimpleNamespace(url='http://127.0.0.1:1234', target=prep)
    backend = AgentEnvRuntime(session)
    assert backend.shell is not None and not backend.ablation and not backend.guest_drop
    assert not prep['require_prepared'] and prep['hf_counters']
    assert target['require_prepared'] and 'host_cache_policy' in target
    assert cache_key(prep, profile, {}, [workload]) == cache_key(target, profile, {}, [workload])
    assert runtime.image_reference(prep, workload) == workload['spec']['image']['reference']


@pytest.mark.parametrize('policy,restores', [('resume', 3), ('restore', 6)])
def test_hf_receipt_binds_physical_restores(policy, restores):
    from evaluation.rollout.matrix import validate_receipt

    case = dict(backend=UPSTREAM, case_id='case', build_id='build', config_id='config',
                host_id='host', events_sha256='graph', verify=True, expected_rollouts=4,
                hf_input='image', parent_policy=policy, expected_restores=restores)
    result = dict(case, status='PASS', run_id='run', service_cleanup={'verified': True},
                  trace_version=2, replay_equivalent=True, infra_status='ok',
                  verified_rollouts=4, completed_rollouts=4, successful_rollouts=3,
                  physical_restores=restores)
    validate_receipt(case, result)
    for change in (dict(parent_policy='other'), dict(physical_restores=9-restores)):
        with pytest.raises(ValueError, match='parent policy or physical restore'):
            validate_receipt(case, dict(result, **change))


def test_parent_exit_is_counted_once_on_restore_chain():
    from evaluation.ablation.audit import _chain

    save = dict(event_id='e1', group_id='g0', branch_id='r1', turn_id=1, kind='SNAPSHOT',
                after=[], payload=dict(purpose='rollout', checkpoint_id='cut'))
    tool = dict(save, event_id='e2', kind='TOOL', after=['e1'])
    saved = dict(save, end_ns=30, elapsed_ns=30, checkpoint_pause_ns=5,
                 parent_retire=dict(event_id='e1:retire', kind='RETIRE', elapsed_ns=10, end_ns=30),
                 parent_restore=dict(event_id='e1:restore', kind='FORK', elapsed_ns=20, end_ns=50))
    result = dict(parent_policy='restore', elapsed_ns=55, events=[saved, dict(tool, elapsed_ns=5, end_ns=55)])
    times = _chain(result, [save, tool])
    assert times['chain_snapshot_s'] == 15e-9
    assert times['chain_retire_s'] == 10e-9
    assert sum(times.values()) == pytest.approx(55e-9)
