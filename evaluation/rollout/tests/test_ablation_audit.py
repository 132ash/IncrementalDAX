"""Exercise the offline publication checks with small synthetic receipts only."""
import csv
import json

import pytest

from evaluation.ablation import audit
from evaluation.ablation.plan import schedule
from evaluation.rollout.backends import UPSTREAM, VARIANTS


def records():
    for plan in schedule():
        for n in (1, 2):
            for i, v in enumerate(plan[f'round_{n}_order'].split('|'), 1):
                seq = (n - 1) * 4 + i
                yield dict(scenario=plan['scenario'], variant=v, round=n, sequence=seq, backend=VARIANTS[v],
                           batch='batch', status='PASS', resident_bytes=0, model_wait_s=0,
                           events_sha256=plan['events_sha256'],
                           run_id=f"{plan['scenario']}-{seq}", verified=4, completed=4, passed=3,
                           guest_drops=int(plan['snapshots']) if v == 'A-drop' else 0,
                           **{k: int(plan[k]) for k in ('starts', 'snapshots', 'forks', 'tools')})


def test_export_requires_all_accepted_rows_before_touching_an_old_report(tmp_path):
    rows = list(records())
    path = tmp_path / 'report.csv'
    path.write_text('archive')
    for bad in (rows[:-1], rows[::-1], [*rows[:-1], rows[-2]], [dict(rows[0], tools=0), *rows[1:]],
                [dict(rows[0], batch='other'), *rows[1:]], [dict(rows[0], resident_bytes=4096), *rows[1:]]):
        with pytest.raises(ValueError):
            audit.write_csv(bad, path)
        assert path.read_text() == 'archive'
    audit.write_csv(rows, path)
    with path.open() as stream:
        exported = list(csv.DictReader(stream))
    assert [r['run_id'] for r in exported] == [r['run_id'] for r in rows]
    assert all(r['passed'] == '3' for r in exported)


def test_attempt_order_original_receipt_and_retry_journal(tmp_path, monkeypatch):
    cases = list(records())[:8]
    plan = schedule()[0]
    state = dict(cases=cases, attempts=[], status='PASS')
    monkeypatch.setattr(audit, 'validate_receipt', lambda case, r: None)
    for i, case in enumerate([cases[0], *cases], 1):
        directory = tmp_path / f'attempt-{i:04d}'
        directory.mkdir()
        receipt = dict(status='PASS', run_id=str(i))
        if i == 1:
            receipt.update(status='FAIL', error='residency', service_cleanup=dict(verified=True))
            (directory / 'pre-run-backing-residency.json').write_text(json.dumps(dict(run_id='1')))
        (directory / 'result.json').write_text(json.dumps(receipt))
        state['attempts'].append(dict(attempt=i, case=case, status=receipt['status'], result=receipt))
    with pytest.raises(ValueError, match='retry'):
        list(audit._attempts(tmp_path, state, plan))
    state['attempts'][1]['retry_reason'] = 'service warmed a layer'
    assert len(list(audit._attempts(tmp_path, state, plan))) == 9
    with pytest.raises(ValueError, match='reordered'):
        list(audit._attempts(tmp_path, dict(state, cases=cases[::-1]), plan))
    state['attempts'][1]['result']['run_id'] = 'other'
    with pytest.raises(ValueError, match='original result'):
        list(audit._attempts(tmp_path, state, plan))


def test_cgroup_series_includes_eviction_boundary_and_uses_trapezoids(tmp_path):
    monitor = tmp_path / 'monitor'
    monitor.mkdir()
    samples = [dict(boundary=label, monotonic_ns=i*10**8, memory_current=current*2**30,
                    cpu=dict(cgroup=dict(usage_usec=i), ksmd_requested=False),
                    memory_peak=6*2**30, memory_stat=dict(anon=1024), io_stat=dict(rbytes=i, wbytes=0))
               for i, (label, current) in enumerate([('start', 1), (None, 3), ('end', 5)], 1)]
    series = monitor / 'host-timeseries.jsonl'
    series.write_text(''.join(json.dumps(r) + '\n' for r in samples))
    summary = dict(samples=3, interval_seconds=.1, memory_peak_bytes=6*2**30, memory_gib_seconds=.6,
                   host_total_cpu=dict(usage_usec=2),
                   anon_peak_bytes=1024, io_delta=dict(rbytes=2, wbytes=0))
    (monitor / 'host-summary.json').write_text(json.dumps(summary))
    row = dict(summary, rollout_start_monotonic_ns=10**8 + 1, elapsed_ns=10**8, host_monitor_samples=3)
    audit._audit_monitor(tmp_path, row, 10**8)
    with pytest.raises(ValueError, match='eviction'):
        audit._audit_monitor(tmp_path, row, 10**8 + 1)
    samples[1]['memory_current'] += 4096
    series.write_text(''.join(json.dumps(r) + '\n' for r in samples))
    with pytest.raises(ValueError, match='integral'):
        audit._audit_monitor(tmp_path, row, 10**8)


def test_first_tool_measures_only_the_restored_vm_root_drive():
    vm = dict(sandbox_id='child', diskseq=23)
    child = dict(group_id='g', branch_id='c')
    parent = dict(group_id='g', branch_id='p')
    sample = dict(diskseq=23, read_sectors=10, write_sectors=20)
    first = dict(child, kind='TOOL', elapsed_ns=10**9, root_io_before=sample,
                 root_io_after=dict(sample, read_sectors=21, write_sectors=30))
    events = [dict(child, kind='FORK', sandbox_id='child'), dict(parent, kind='TOOL'), first,
              dict(child, kind='TOOL')]
    assert audit._first_fork_tools(events, [vm], True) == dict(
        first_fork_tool_sum_s=1, first_fork_tools=1, first_fork_read_bytes=11*512, first_fork_write_bytes=10*512)
    for change in (dict(diskseq=17), dict(read_sectors=1), dict(write_sectors=-1)):
        first['root_io_after'] = dict(sample, **change)
        with pytest.raises(ValueError):
            audit._first_fork_tools(events, [vm], True)


def test_private_feedback_and_failed_task_stay_in_the_denominator():
    branch = dict(group_id='g', branch_id='b')
    observed = dict(exit_code=0, signal=None, timed_out=False)
    event = dict(branch, kind='TOOL', event_id='t', turn_id=1)
    verify = dict(branch, kind='VERIFY', event_id='v', turn_id=None)
    frozen = [dict(event, after=[], payload=dict(expected=observed, feedback_id='expected')),
              dict(verify, after=['t'], payload=dict(task_reward=1))]
    tool = dict(event, status='PASS', start_ns=0, end_ns=9, elapsed_ns=9,
                observed=observed, strict_match=False, feedback_id='actual')
    grade = dict(verify, status='PASS', start_ns=9, end_ns=10, elapsed_ns=1,
                 verifier=dict(exit_code=1, timed_out=False), task_reward=0, reward_matches_capture=False)
    r = dict(events=[tool, grade], mode='oracle-tvcache', elapsed_ns=10,
             terminal=[dict(branch, task_reward=0)], different_tool_ids=['t'],
             tools=[dict(event_id='t', result=observed, cache_hit=False)], returned_tools=1,
             backend=UPSTREAM, vmm_ksm_states=[], rollout_start_monotonic_ns=1, vm_lifetimes=[], snapshot_lifetimes=[])
    audit._audit_graph(r, frozen)
    frozen[0]['payload']['oracle_shared'] = True
    with pytest.raises(ValueError, match='shared'):
        audit._audit_graph(r, frozen)
    frozen[0]['payload']['oracle_shared'] = False
    grade.update(start_ns=8, elapsed_ns=2)
    with pytest.raises(ValueError, match='dependency'):
        audit._audit_graph(r, frozen)


def test_nested_save_must_belong_to_the_restored_vm():
    rows, frozen = [], []

    def event(kind, branch, sandbox=None, checkpoint=None, **extra):
        row = dict(kind=kind, branch_id=branch, group_id='g', turn_id=2, **extra)
        if sandbox:
            row.update(sandbox_id=sandbox)
        if checkpoint:
            row.update(checkpoint_id=checkpoint, snapshot_id='snap-' + checkpoint)
        if kind == 'SNAPSHOT':
            row.update(start_ns=1, end_ns=11, create_start_ns=101, create_ns=5, checkpoint_pause_ns=3)
        rows.append(row)
        frozen.append(dict(payload=dict(checkpoint_id=checkpoint, **extra)))

    event('START', 'p', 'vm-1')
    event('SNAPSHOT', 'p', 'vm-1', 's1')
    event('FORK', 'c', 'vm-2', 's1', parent_branch_id='p', parent_turn_id=2)
    event('SNAPSHOT', 'c', 'vm-2', 's2')
    event('RETIRE', 'c', 'vm-2')
    event('RELEASE', 'c', checkpoint='s2')
    event('RETIRE', 'p', 'vm-1')
    event('RELEASE', 'p', checkpoint='s1')
    r = dict(backend=UPSTREAM, events=rows, rollout_start_monotonic_ns=100, vm_lifetimes=[], snapshot_lifetimes=[],
             vmm_ksm_states=[dict(sandbox_id=f'vm-{i}', pid=i) for i in (1, 2)])
    audit._audit_links(r, frozen)
    rows[3]['sandbox_id'] = 'vm-1'
    with pytest.raises(ValueError, match='owner'):
        audit._audit_links(r, frozen)
    rows[3]['sandbox_id'] = 'vm-2'
    rows[2]['parent_turn_id'] = 5
    with pytest.raises(ValueError, match='parent'):
        audit._audit_links(r, frozen)


def test_wall_chain_follows_latest_finish_across_dependencies_without_double_counting():
    frozen, rows = [], []

    def add(kind, start, end, *parents, pause=0):
        eid = str(len(rows))
        frozen.append(dict(event_id=eid, after=list(parents)))
        rows.append(dict(kind=kind, event_id=eid, start_ns=start*10**9, end_ns=end*10**9,
                         elapsed_ns=(end-start)*10**9, checkpoint_pause_ns=pause*10**9))
        return eid

    root = add('START', 0, 2)
    snap = add('SNAPSHOT', 3, 6, root, pause=1)
    trunk = add('TOOL', 6, 11, snap)
    restore = add('FORK', 6, 10, snap)
    child = add('TOOL', 11, 13, restore)
    add('RELEASE', 13, 14, child, trunk)
    add('RETIRE', 11, 12, trunk)
    result = audit._chain(dict(events=rows, elapsed_ns=15*10**9), frozen)
    assert result == dict(chain_start_s=2, chain_snapshot_s=2, chain_pause_s=1, chain_tool_s=2, chain_fork_s=4,
                          chain_release_s=1, chain_verify_s=0, chain_retire_s=0, chain_other_s=3)
    assert sum(result.values()) == 15


def test_first_maximum_uses_one_sample_and_preserves_the_true_peak():
    GIB = 2**30
    samples = [
        dict(monotonic_ns=t, memory_current=(a + f) * GIB,
             memory_stat=dict(anon=a * GIB, file=f * GIB, shmem=1, file_mapped=2, kernel=3))
        for t, a, f in [(1, 6, 1), (2, 4, 4), (3, 3, 5)]
    ]
    events = [dict(kind='TOOL', event_id='e1', start_ns=0, end_ns=2),
              dict(kind='TOOL', event_id='e2', start_ns=1, end_ns=3),
              dict(kind='VERIFY', event_id='e3', start_ns=2, end_ns=4)]
    row = audit._peak_sample(samples, dict(memory_peak_bytes=9 * GIB, rollout_start_monotonic_ns=0, events=events))
    assert row['sample_events'] == 'TOOL:e2|VERIFY:e3'
    assert (row['sample_line'], row['sample_current_gib'], row['sample_anon_gib'], row['sample_file_gib']) == (
        2, 8, 4, 4)
