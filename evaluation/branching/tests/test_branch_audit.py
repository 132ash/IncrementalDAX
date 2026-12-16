"""Audit mutations of small local receipts without running any guest commands."""
import asyncio
from copy import deepcopy
import json

import pytest

from IDAX_sandbox.scripts.build_manifest import build_identity, provenance
from evaluation.branching import audit
from evaluation.branching.tests.recorded_replay import rehearse
from evaluation.rollout.backends import STATIC, UPSTREAM, IDAX, get_profile
from evaluation.rollout.events import feedback, identity, load_campaign, observation
from evaluation.rollout.replay import Replay, physical_events
from evaluation.rollout.tests.test_dag_replay import BranchBackend, record_group
from evaluation.rollout.vm.damon import STATIC_ARGS, boot_args


def test_preflight_requires_matching_native_bases_and_locked_zero():
    task = 'build-cython-ext'
    meta = dict(task_id=task, image=dict(digest='sha256:' + 'b'*64), resources=dict(memory_mib=8192, vcpu=2))
    manifest = dict(fair=True, damon=dict(word.split('=') for word in STATIC_ARGS.split()), builds={},
                    prepared={task: {}}, base_sha256={task: {}},
                    guest_args={task: dict.fromkeys(audit.SYSTEMS, boot_args(8192))})
    for flavor in ('upstream', 'integrated'):
        build = manifest['builds'][flavor] = provenance(flavor, fair=True)
        fc = dict(sha256=audit.ZERO_FIRECRACKER_SHA256 if flavor == 'integrated' else 'c'*64,
                  size=4096, path='firecracker')
        build['artifacts'] = dict(firecracker=fc)
        build['build_id'] = build_identity(build)
    for backend in audit.SYSTEMS:
        p = get_profile(backend, fair=True)
        spec = dict(conversion_env=p['env'], build_id=manifest['builds'][p['build_flavor']]['build_id'],
                    images=['local/task@' + meta['image']['digest']])
        manifest['prepared'][task][backend] = dict(root=backend, spec=spec)
        if backend != UPSTREAM:
            manifest['base_sha256'][task][backend] = dict.fromkeys(['base.data', 'base.index', 'root.nodes'], 'a'*64)
    audit.check_inputs(manifest, meta)
    changed = deepcopy(manifest)
    changed['base_sha256'][task][IDAX]['base.index'] = 'f'*64
    with pytest.raises(ValueError, match='base mismatch'):
        audit.check_inputs(changed, meta)
    changed = deepcopy(manifest)
    changed['prepared'][task][STATIC]['spec']['conversion_env']['IDAX_RAM_ZEROED'] = 'off'
    with pytest.raises(ValueError, match='different preflight'):
        audit.check_inputs(changed, meta)
    build = manifest['builds']['integrated']
    build['artifacts']['firecracker']['sha256'] = '0'*64
    build['build_id'] = build_identity(build)
    with pytest.raises(ValueError, match='explicit ZERO'):
        audit.check_inputs(manifest, meta)


def test_audit_bpo_feedback_tasks_and_readiness(tmp_path):
    class Backend(BranchBackend):
        async def fork(self, snapshot):
            await asyncio.sleep(0)
            return await super().fork(snapshot)

    campaign = load_campaign(record_group(tmp_path, bpo=True))
    meta, events = campaign
    replay = Replay(Backend(bpo=True), campaign, wait='zero', parent_policy='restore',
                    checkpoint_pause_ns=audit.CHECKPOINT_PAUSE_NS)

    async def run():
        return await asyncio.wait_for(replay.run({}), 2)

    result = asyncio.run(run())
    rows = result['events']
    ops = [dict(operation='start'), dict(operation='snapshot')]
    ops += [dict(operation='fork', sandbox_id=e['sandbox_id'], snapshot_id=e['snapshot_id'],
                 executable_ready_ns=2, restore_request_ns=1, reconnect_ns=1)
            for e in physical_events(rows) if e['kind'] == 'FORK']
    result['lifecycle'] = ops
    case = dict(expected_rollouts=4, expected_restores=4, parent_policy='restore')
    counts = audit._lifecycle(result, case, meta)
    assert counts == dict(starts=1, snapshots=1, forks=3, physical_restores=4, tools=14)
    ops[-1]['executable_ready_ns'] = result['elapsed_ns'] + 1
    with pytest.raises(ValueError, match='readiness'):
        audit._lifecycle(result, case, meta)
    ops[-1]['executable_ready_ns'] = 2
    with pytest.raises(ValueError, match='physical restore'):
        audit._lifecycle(result, dict(case, expected_restores=3), meta)
    decisions = audit._decisions(events, rows)
    assert decisions['shared_tools'] == 2
    assert sorted(json.loads(decisions['rewards']).values()) == [0, 1, 1, 1]
    first, *_, last = [e for e in rows if e['kind'] == 'TOOL']
    last.update(feedback_id='different', strict_match=False)
    assert audit._decisions(events, rows) == decisions  # only private feedback changed
    first.update(feedback_id='different', strict_match=False)
    changed = audit._decisions(events, rows)
    assert changed['shared_feedback_sha256'] != decisions['shared_feedback_sha256']
    assert changed['shared_feedback_diffs'] == 1
    diff, = json.loads(changed['shared_feedback_changes'])
    assert diff['event_id'] == first['event_id'] and diff['fields'] == ['feedback_id']
    events[int(first['event_id'][1:])]['payload']['oracle_shared'] = True
    with pytest.raises(ValueError, match='shared feedback'):
        audit._decisions(events, rows)


def test_different_probe_results_cannot_hide_behind_the_same_sum():
    events = [dict(event_id='s' + name, kind='SCORE', payload=dict(command=name, check_id=name, score=i))
              for i, name in enumerate(('build', 'import'))]
    rows = [dict(branch_id='r1', score=i) for i in range(2)]
    assert audit._decisions(events, rows)['selection_sha256']
    with pytest.raises(ValueError, match='public check'):
        audit._decisions(events, rows[::-1])
    rows[0] = dict(branch_id='r1', decision=dict(score=0))
    with pytest.raises(ValueError, match='public check'):
        audit._decisions(events, rows)


def test_natural_stop_needs_no_fabricated_tool_measurement():
    branch = dict(group_id='g0', branch_id='r2')
    rows = [dict(branch, kind='FORK', sandbox_id='vm'), dict(branch, kind='TERMINAL')]
    vms = [dict(sandbox_id='vm', diskseq=8)]
    assert audit.fair._first_fork_tools(rows, vms, True, allow_early_stop=True)['first_fork_tools'] == 0
    rows.insert(1, dict(branch, kind='TOOL'))
    with pytest.raises(ValueError, match='root I/O'):
        audit.fair._first_fork_tools(rows, vms, True, allow_early_stop=True)


def test_rehearsal_recomputes_complete_streams_and_accounts_for_clipped_text(tmp_path):
    campaign = load_campaign(record_group(tmp_path, bpo=True))
    meta, events = campaign
    meta['budgets']['max_tool_output_bytes'] = 128
    tools = [e['payload'] for e in events if e['kind'] == 'TOOL']
    blank = feedback(dict(exit_code=0, stdout='', stderr=''))
    journal = {identity(blank): blank}
    for p, text in zip(tools, ('完整输出\nstderr:\n', 'x' * 200)):
        out = dict(exit_code=1, stdout=text, stderr='error')
        visible = feedback(out, 128)
        p.update(expected=observation(out), feedback_id=identity(visible))
        journal[identity(visible)] = visible
    sample = asyncio.run(rehearse(campaign, journal))
    assert sample == dict(simulation=True, campaign=meta['campaign_id'], events=len(events), clipped=1,
                          tools=14, checks=0, restores=4, terminals=4)
    tools[0]['expected']['stderr_visible'] = '0' * 64
    with pytest.raises(ValueError, match='recorded replay differs'):
        asyncio.run(rehearse(campaign, journal))
