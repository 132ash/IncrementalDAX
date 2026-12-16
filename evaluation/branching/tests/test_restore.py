"""Exercise four-way barriers and receipt tampering with no VM, model or API."""
import asyncio
from copy import deepcopy
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from evaluation.ablation.audit import _audit_graph
from evaluation.branching.audit import _decisions
from evaluation.rollout.backends import UPSTREAM
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS
from evaluation.rollout.events import TraceState, load_campaign
from evaluation.rollout.replay import Replay, physical_events
from evaluation.rollout.replay.parent import audit_replacements, check_restore_graph
from evaluation.rollout.tests.test_dag_replay import record_group
from evaluation.rollout.tests.test_fair_guest import FairRuntime
from evaluation.rollout.vm import damon, ram


def test_damon_16gib_accounts_for_x86_mmio_gap():
    params = damon._params(damon.boot_args(16384))
    assert params['damon_reclaim.monitor_region_end'] == '18253611008'
    assert params['damon_reclaim.monitor_region_start'] == '4096'
    with pytest.raises(ValueError):
        damon.boot_args(16000)


def test_bpo_fork_requires_post_verification_barrier(tmp_path):
    meta, events = load_campaign(record_group(tmp_path, bpo=True))
    check_restore_graph(meta, events)
    fork = next(e for e in events if e['kind'] == 'FORK')
    fork['after'] = [next(e['event_id'] for e in events if e['kind'] == 'SNAPSHOT')]
    with pytest.raises(ValueError, match='BPO requires'):
        Replay(None, (meta, events), parent_policy='restore')


class Bpo(FairRuntime):
    def __init__(self):
        super().__init__('bpo')
        self.started = 0
        self.siblings = asyncio.Barrier(3)

    async def create(self, workload):
        sid = await super().create(workload)
        n = len(self.vm_evidence)
        self.vm_evidence[-1].update(pid=n, diskseq=n, device=f'/dev/ublkb{n}',
                                    root_sources=[dict(role='upper', device=1, inode=n)])
        return sid

    async def fork(self, snapshot):
        self.started += 1
        assert not self.live
        if self.started > 1:
            await self.siblings.wait()
        return await super().fork(snapshot)


def test_bpo_one_then_three_shares_layers_between_ram_device_generations(tmp_path, monkeypatch):
    def mapping(backend, sid):
        pid = len(backend.vm_evidence)
        seq = 12 if pid == 2 else 15
        return dict(path=f'/dev/ublkb{seq}', device=1, inode=seq, rdev=seq, diskseq=seq,
                    mapped_bytes=8192 << 20, pid=pid)

    monkeypatch.setattr(ram, 'committed_layers', lambda *_: [dict(digest='sha256:' + 'a'*64, size=8192)])
    monkeypatch.setattr(ram, 'ram_backing', mapping)
    monkeypatch.setattr('evaluation.rollout.vm.root_io.after_seal',
                        lambda *_: dict(root_sources=[dict(role='upper', device=1, inode=2)]))
    backend = Bpo()
    campaign = load_campaign(record_group(tmp_path, bpo=True))
    frozen = deepcopy(campaign)
    engine = Replay(backend, campaign, wait='zero', measure_rewards=True, parent_policy='restore',
                    checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)

    async def run():
        return await asyncio.wait_for(engine.run(dict(spec=dict(memory_mib=8192))), 2)

    result = asyncio.run(run())
    assert campaign == frozen and not backend.snapshots and not backend.live
    assert result['status'] == 'PASS' and result['physical_restores'] == 4
    assert result['verified_rollouts'] == 4 and result['successful_rollouts'] == 3
    result.update(evidence=dict(vms=backend.vm_evidence, boot_args=damon.boot_args(8192)),
                  guest_capabilities=backend.capabilities, memory_mib=8192, build_flavor='upstream',
                  backend=UPSTREAM, vmm_ksm_states=backend.vm_evidence, rollout_start_monotonic_ns=engine.origin,
                  guest_kernel_release=damon.UPSTREAM_KERNEL, effective=dict(free_page_reporting=True, damon=True))
    damon.audit_damon(result)
    audit_replacements(result, 'bpo')
    _audit_graph(result, campaign[1])
    rows = physical_events(result['events'])
    vms = {v['sandbox_id']: v for v in backend.vm_evidence}
    ram.audit_ram(rows, vms, bpo=True)
    owner, one, two, three = [e for e in rows if e['kind'] == 'FORK']
    assert owner['ram_backing']['diskseq'] != one['ram_backing']['diskseq']
    original = owner['event_id']
    owner['event_id'] = 'unrelated:restore'
    with pytest.raises(ValueError, match='invalid parent operation'):
        audit_replacements(result, 'bpo')
    owner['event_id'] = original
    two['ram_backing']['diskseq'] += 1
    with pytest.raises(ValueError, match='different RAM backings'):
        ram.audit_ram(rows, vms, bpo=True)
    two['ram_backing']['diskseq'] -= 1
    three['ram_layers'][0]['size'] += 1
    with pytest.raises(ValueError, match='BPO RAM layers'):
        ram.audit_ram(rows, vms, bpo=True)
    one['start_ns'] = owner['end_ns']
    with pytest.raises(ValueError, match='concurrently'):
        audit_replacements(result, 'bpo')


@pytest.fixture
def beam_sampler(monkeypatch):
    tools = Path(__file__).resolve().parents[2] / 'workloads/tools'
    monkeypatch.syspath_prepend(str(tools))
    monkeypatch.syspath_prepend(str(tools / 'tests'))
    from test_beam_schedule import TrackedBackend, search
    return TrackedBackend, search


def test_beam_depth_eight_prunes_and_restores_exactly_four(tmp_path, beam_sampler):
    # Use the live sampler's ordinary recorder and mock provider, including
    # an early terminal. No handcrafted timing or DAG dependencies.
    TrackedBackend, search = beam_sampler

    class Wave(TrackedBackend):
        gate = asyncio.Barrier(4)
        ablation = True
        session = SimpleNamespace(profile={})

        def __init__(self, limit):
            super().__init__(limit)
            self.sandbox_ids = {}

        async def create(self, workload):
            await self.gate.wait()
            sid = await super().create(workload)
            self.sandbox_ids[sid] = f'vm-{sid}'
            return sid

        async def rollout_snapshot(self, sid, event, row):
            start = time.monotonic_ns()
            snapshot = await self.snapshot(sid)
            row.update(create_start_ns=start, create_ns=time.monotonic_ns()-start,
                       snapshot_id=snapshot, sandbox_id=self.sandbox_ids[sid],
                       checkpoint_id=event['payload']['checkpoint_id'])
            return snapshot

    async def run():
        _, campaign, _, _ = await search(tmp_path, fanout=4, max_live_vms=4, depth=8, early=True)
        backend = Wave(campaign[0]['budgets']['max_tool_output_bytes'])
        frozen = deepcopy(campaign)
        engine = Replay(backend, campaign, wait='zero', parent_policy='restore', measure_rewards=True,
                        checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)
        result = await asyncio.wait_for(engine.run({}), 3)
        result.update(backend=UPSTREAM, rollout_start_monotonic_ns=engine.origin,
                      vmm_ksm_states=[dict(sandbox_id=name, pid=sid) for sid, name in backend.sandbox_ids.items()])
        assert not backend.live and not backend.snapshots and backend.peak_vms == 4
        assert campaign == frozen and engine.schedule == campaign[1]
        return result, campaign

    result, (meta, events) = asyncio.run(run())
    assert result['status'] == 'PASS' and result['physical_restores'] == 28
    assert result['verified_rollouts'] == 5  # one early stop plus four leaves
    assert len(result['vm_lifetimes']) == 32 and len(result['snapshot_lifetimes']) == 7
    assert all('parent_restore' not in e for e in result['events'])
    audit_replacements(result, 'beam-search')
    _audit_graph(result, events)
    assert _decisions(events, result['events'])['shared_tools'] == 7
    score = next(e for e in result['events'] if e['kind'] == 'SCORE')
    score['score'] ^= 1
    with pytest.raises(ValueError, match='different frozen result'):
        _audit_graph(result, events)
    fork = next(e for e in events if e['kind'] == 'FORK')
    deps = fork['after']
    fork['after'] = [next(e['event_id'] for e in events if e['kind'] == 'SNAPSHOT')]
    with pytest.raises(ValueError, match='before winner exit'):
        check_restore_graph(meta, events)
    fork['after'] = deps
    next(e['payload'] for e in events if e['kind'] == 'SELECT')['selected'] = ['other']
    with pytest.raises(ValueError, match='wrong beam selection'):
        check_restore_graph(meta, events)


@pytest.mark.parametrize('error', ['extra selection', 'premature score'])
def test_beam_rejects_otherwise_valid_decision_sequences(tmp_path, beam_sampler, error):
    _, search = beam_sampler
    _, (meta, events), _, _ = asyncio.run(search(tmp_path, fanout=4, max_live_vms=4))
    prune = next(e for e in events if e['kind'] == 'PRUNE')
    if error == 'extra selection':
        wrong = dict(prune, kind='SELECT', event_id='wrong',
                     payload=dict(rule='top-b', tie_break='branch_id', selected=[prune['branch_id']]))
        events.insert(events.index(prune), wrong)
        prune['after'] = ['wrong']
        reason = 'wrong beam selection'
    else:
        branch = {e['kind']: e for e in events if e['branch_id'] == prune['branch_id']}
        score, wait = branch['SCORE'], branch['MODEL_WAIT']
        events.remove(score)
        events.insert(events.index(wait), score)
        score['after'], wait['after'] = wait['after'], [score['event_id']]
        prune['after'].append(branch['TURN_END']['event_id'])
        reason = 'beam score before candidate turn'
    state = TraceState(meta)
    for seq, e in enumerate(events):
        e['seq'] = seq
        state.consume(e)
    state.finish()
    with pytest.raises(ValueError, match=reason):
        check_restore_graph(meta, events)
