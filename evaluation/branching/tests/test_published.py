"""Cross-check the b16 public export without private receipts, guest tools or a running host."""
from collections import Counter, defaultdict
import csv
from functools import cache
from hashlib import sha256
import json
from math import isclose, isfinite
from pathlib import Path
import re

import pytest

from evaluation.branching.analysis import totals


DATA = Path(__file__).resolve().parents[1] / 'results' / 'b16'
TASKS = {'pdf': 'mozilla__pdf.js-20957', 'cython': 'build-cython-ext'}
STRATEGIES = {'bpo': 'bpo', 'tvcache': 'oracle-tvcache', 'beam': 'beam-search'}
SCENARIOS = [f'{task}-{shape}' for task in TASKS for shape in STRATEGIES]
BACKENDS = {'A': 'agentenv-upstream', 'S': 'idax-static', 'C': 'idax-full'}
GUEST_PAGES = (8 << 30) // 4096


@cache
def table(name):
    with (DATA / f'{name}.csv').open(encoding='utf-8', newline='') as stream:
        return list(csv.DictReader(stream))


def unique(rows, key):
    indexed = {r[key]: r for r in rows}
    assert len(indexed) == len(rows)
    return indexed


def test_export_digests_and_frozen_protocol():
    sums = (DATA / 'SHA256SUMS').read_text().splitlines()
    names = set()
    for line in sums:
        digest, name = line.split('  ')
        assert Path(name).name == name and name not in names
        assert sha256((DATA / name).read_bytes()).hexdigest() == digest, name
        names.add(name)
    # Separate analysis and documentation may live alongside the original export.
    assert {'protocol.json', 'results.md', 'sampling.csv', 'graphs.csv', 'metrics.csv', 'cuts.csv',
            'pairs.csv', 'failures.csv', 'candidates.csv', 'artifacts.csv', 'prefixes.csv'} <= names
    protocol = json.loads((DATA / 'protocol.json').read_text())
    assert protocol['batch'] == 'b16'
    assert sorted(protocol['missing']) == sorted('duckdb-' + s for s in STRATEGIES)
    assert protocol['config_ids'].keys() == set(SCENARIOS)
    assert protocol['base_sha256'].keys() == protocol['guest_args'].keys() == set(TASKS.values())
    assert protocol['builds']['integrated']['firecracker_sha256'] == (
        'a601d7fbe7e4ef3198ef3c642dda53ae09416c32cb15afee2aef1abb7bb3a508')
    for task, bases in protocol['base_sha256'].items():
        assert bases[BACKENDS['S']] == bases[BACKENDS['C']]
        assert bases[BACKENDS['C']].keys() == {'base.data', 'base.index', 'root.nodes'}
        args = protocol['guest_args'][task]
        assert args.keys() == set(BACKENDS.values()) and len(set(args.values())) == 1
        params = dict(word.split('=') for word in args[BACKENDS['A']].split()
                      if word.startswith(('damon_reclaim.', 'page_reporting.')))
        assert params == {**protocol['damon'], 'damon_reclaim.monitor_region_start': '4096',
                          'damon_reclaim.monitor_region_end': str(9 << 30)}
        assert params['damon_reclaim.enabled'] == 'Y' and params['page_reporting.page_reporting_order'] == '6'
    for run in table('metrics'):
        backend = BACKENDS[run['variant']]
        build = protocol['builds']['upstream' if run['variant'] == 'A' else 'integrated']
        assert all(run[k] == build[k] for k in ('build_id', 'firecracker_sha256'))
        assert run['backend'] == backend and run['config_id'] == protocol['config_ids'][run['scenario']][backend]


def test_sampling_failures_and_first_qualifying_selection():
    attempts = table('sampling')
    assert Counter(a['status'] for a in attempts) == {'PASS': 8, 'FAIL': 11}
    assert len(unique(attempts, 'id')) == len(unique(attempts, 'receipt_sha256')) == 19
    assert all(a['cleanup_verified'] == 'True' and a['reason'] for a in attempts)
    assert {a['id'] for a in attempts if a['id'].startswith('duckdb-')} == {'duckdb-bpo-01'}
    graphs = unique(table('graphs'), 'scenario')
    assert list(graphs) == SCENARIOS
    assert [g['order'] for g in graphs.values()] == ['ASC', 'SCA', 'CAS'] * 2
    for name, graph in graphs.items():
        task, shape = name.split('-')
        assert (graph['task_id'], graph['strategy']) == (TASKS[task], STRATEGIES[shape])
        choices = sorted((a for a in attempts if a['id'].startswith(name + '-') and a['status'] == 'PASS'),
                         key=lambda a: int(a['id'].rsplit('-', 1)[1]))
        selected = next((a for a in choices if json.loads(a['qualified_cuts'])), choices[0])
        assert selected['id'] == graph['attempt']
        assert all(selected[k] == graph[k] for k in selected.keys() & graph.keys())
        assert (graph['events_sha256'] != graph['source_events_sha256']) == (shape == 'tvcache')
        starts, saves, restores = {'bpo': (1, 1, 4), 'tvcache': (1, 3, 6), 'beam': (4, 7, 28)}[shape]
        assert [int(graph[k]) for k in ('starts', 'snapshots', 'restores')] == [starts, saves, restores]
        assert graph['terminal_paths'] == '4' and graph['early_stop'] == 'False'
    assert sum(int(g['tools']) for g in graphs.values()) == 601
    assert {n for n, g in graphs.items() if not json.loads(g['qualified_cuts'])} == {'cython-tvcache'}


def test_complete_serial_matrix_and_terminal_outcomes():
    runs = table('metrics')
    assert not table('failures')
    assert len(unique(runs, 'run_id')) == len(unique(runs, 'receipt')) == 18
    assert [int(r['sequence']) for r in runs] == list(range(1, 19))
    assert len({r['host_id'] for r in runs}) == 1
    assert all(r['batch'] == 'b16' and r['status'] == 'PASS' and r['cleanup_verified'] == 'True'
               and float(r['model_wait_s']) == 0 for r in runs)
    for field, total in dict(tools=1803, starts=36, snapshots=66, physical_restores=228, verified=72,
                             passed=63, feedback_diffs=134, shared_feedback_diffs=0).items():
        assert sum(int(r[field]) for r in runs) == total, field
    for r in runs:
        rewards, grades = (json.loads(r[k]) for k in ('rewards', 'verifiers'))
        assert rewards.keys() == grades.keys()
        assert len(grades) == int(r['verified']) == int(r['completed']) == 4
        assert sum(rewards.values()) == int(r['passed'])
        for branch, grade in grades.items():
            assert grade['exit_code'] in (0, 1) and not grade['patch_conflict']
            assert rewards[branch] == int(grade['exit_code'] == 0)
            if r['task_id'] == TASKS['cython']:
                assert grade['pytest'] == {'passed': 11}
        assert json.loads(r['shared_feedback_changes']) == []
        assert 0 <= int(r['feedback_diffs']) <= int(r['tools']) - int(r['shared_tools'])
        assert float(r['peak_gib']) == int(r['memory_peak_bytes']) / 2**30
        assert float(r['elapsed_s']) == int(r['elapsed_ns']) / 1e9
        assert int(r['io_bytes']) == int(r['read_bytes']) + int(r['write_bytes'])


def test_recompute_all_six_comparisons():
    graphs, pairs = (unique(table(name), 'scenario') for name in ('graphs', 'pairs'))
    assert graphs.keys() == pairs.keys() == set(SCENARIOS)
    for name, pair in pairs.items():
        graph = graphs[name]
        systems = unique([r for r in table('metrics') if r['scenario'] == name], 'variant')
        assert ''.join(systems) == graph['order'] == pair['order']
        assert systems.keys() == BACKENDS.keys()
        for key in ('task_id', 'strategy', 'events_sha256', 'snapshots', 'restores'):
            assert graph[key] == pair[key]
        for key in ('task_id', 'strategy', 'events_sha256', 'snapshots', 'tools', 'image_digest', 'starts'):
            assert {r[key] for r in systems.values()} == {graph[key]}
        for key, flag in [('rewards', 'rewards_equal'), ('verifiers', 'verifiers_equal'),
                          ('selection_sha256', 'decision_equal'), ('shared_feedback_sha256', 'shared_feedback_equal')]:
            assert len({r[key] for r in systems.values()}) == 1 and pair[flag] == 'True'
        for variant, run in systems.items():
            assert run['physical_restores'] == graph['restores'] and run['passed'] == graph['sample_passed']
            assert run['campaign'] == graph['attempt'] + ('-oracle' if name.endswith('tvcache') else '')
            for key in ('peak_gib', 'gib_s', 'elapsed_s', 'create_sum_s', 'executable_ready_sum_s',
                        'io_bytes', 'passed', 'verified'):
                assert pair[f'{variant}_{key}'] == run[key]
        for key in ('peak_gib', 'gib_s', 'elapsed_s'):
            cost = {v: float(r[key]) for v, r in systems.items()}
            assert all(isfinite(x) and x > 0 for x in cost.values())
            for base in 'AS':
                expected = 1 - cost['C'] / cost[base]
                assert isclose(float(pair[f'saving_vs_{base}_{key}']), expected, rel_tol=1e-12)


def test_integral_split_and_published_totals():
    pairs, metrics, cuts = totals.load(DATA)
    rows = list(totals.summaries(metrics, cuts))
    for row, saved in zip(rows, table('totals'), strict=True):
        assert row.keys() == saved.keys()
        for key, value in row.items():
            if isinstance(value, float):
                assert value == pytest.approx(float(saved[key]), rel=1e-12)
            else:
                assert str(value) == saved[key]
    terms = []
    for p in pairs:
        ms, mc, time, memory = totals.decompose(p)
        assert ms * float(p['S_elapsed_s']) == pytest.approx(float(p['S_gib_s']))
        assert mc * float(p['C_elapsed_s']) == pytest.approx(float(p['C_gib_s']))
        assert time + memory == pytest.approx(float(p['S_gib_s']) - float(p['C_gib_s']))
        terms.append((time, memory))
    assert [sum(col) for col in zip(*terms)] == pytest.approx([144.192815, 8.821938])
    late = [c for c in cuts if c['scenario'] == 'pdf-beam' and c['variant'] == 'C' and c['cut'] != 'r1@1']
    assert len(late) == 6 and sum(int(c['incremental_installed_pages']) for c in late) == 59
    assert sum(int(c['handoff_ns']) for c in late) / 1e9 == pytest.approx(1.683, abs=.0005)


@pytest.mark.parametrize('name,key,reason', [
    ('metrics', 'host_id', 'different host'),
    ('metrics', 'events_sha256', 'unpaired graphs'),
    ('pairs', 'S_peak_gib', 'invalid paired cost'),
    ('cuts', 'run_id', 'wrong cut counts'),
])
def test_reject_mismatched_exports_even_with_updated_checksums(tmp_path, name, key, reason):
    checksums = []
    for stem in ('graphs', 'metrics', 'pairs', 'cuts'):
        rows = [r.copy() for r in table(stem)]
        if stem == name:
            rows[0][key] = '0'
        path = tmp_path / (stem + '.csv')
        with path.open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)
        checksums.append(f'{sha256(path.read_bytes()).hexdigest()}  {path.name}\n')
    (tmp_path / 'SHA256SUMS').write_text(''.join(checksums))
    with pytest.raises(ValueError, match=reason):
        totals.load(tmp_path)


def test_peak_sample_uses_relative_clock_and_half_open_events(tmp_path):
    run = dict(run_id='a', events_sha256='b', scenario='pdf-bpo', variant='S', receipt='result.json')
    events = [dict(kind='TOOL', event_id='end', start_ns=0, end_ns=4),
              dict(kind='VERIFY', event_id='start', start_ns=4, end_ns=9)]
    receipt = dict(run, rollout_start_monotonic_ns=100, events=events)
    (tmp_path / 'result.json').write_text(json.dumps(receipt))
    (tmp_path / 'monitor').mkdir()
    samples = [dict(monotonic_ns=t, memory_current=m, memory_stat={'file': 3}) for t, m in [(103, 5), (104, 7)]]
    (tmp_path / 'monitor/host-timeseries.jsonl').write_text('\n'.join(map(json.dumps, samples)))
    assert totals.peak_sample(tmp_path, run) == (4, 7, {'file': 3}, ['VERIFY/start'])
    with pytest.raises(ValueError, match='wrong receipt'):
        totals.peak_sample(tmp_path, dict(run, run_id='foreign'))


def test_explicit_zero_records_are_distinct_from_zero_payloads():
    cuts = table('cuts')
    assert len(unique(cuts, 'snapshot_id')) == 66
    totals = Counter()
    for c in cuts:
        v = c['variant']
        payload, zeros, records = (int(c[k]) for k in ('payload_pages', 'zero_payload_pages', 'zero_record_pages'))
        assert 0 <= zeros <= payload and 0 <= records <= GUEST_PAGES - payload
        assert payload * 4096 == int(c['payload_bytes']) < int(c['ram_layer_bytes'])
        assert re.fullmatch('[0-9a-f]{64}', c['layer_sha256'])
        totals[v] += records
        if v == 'A':
            assert records == 0 and not c['installed_pages'] and not c['handoff_ns']
        else:
            base, incremental = int(c['base_installed_pages']), int(c['incremental_installed_pages'])
            assert min(base, incremental) >= 0 and base + incremental == int(c['installed_pages'])
            if v == 'S':
                assert base == incremental == 0
    assert totals == {'A': 0, 'S': 11237621, 'C': 11210570}
    assert sum(int(c['incremental_installed_pages'] or 0) for c in cuts) == 325898


def numbers(cut, key):
    values = [int(x) for x in cut[key].split('|')]
    assert len(values) == int(cut['physical_restores'])
    return values


def test_reconstruct_cut_timing_and_successor_totals():
    runs = unique(table('metrics'), 'run_id')
    cuts = defaultdict(list)
    for c in table('cuts'):
        cuts[c['run_id']].append(c)
    assert cuts.keys() == runs.keys()
    for run_id, rows in cuts.items():
        r = runs[run_id]
        assert len(unique(rows, 'checkpoint_id')) == int(r['snapshots'])
        assert sum(int(c['installed_pages'] or 0) for c in rows) == int(r['installed_pages'])
        for key, metric in [('create_ns', 'create_sum_s'), ('checkpoint_pause_ns', 'checkpoint_pauses_s'),
                            ('handoff_ns', 'handoff_sum_s'), ('executable_ready_ns', 'executable_ready_sum_s')]:
            total = sum(int(n or 0) for c in rows for n in c[key].split('|'))
            assert total / 1e9 == float(r[metric])
        for op in ('read', 'write'):
            assert sum(sum(numbers(c, f'first_tool_root_{op}_bytes')) for c in rows) == int(r[f'first_fork_{op}_bytes'])
        restored = set()
        for c in rows:
            assert all(c[k] == r[k] for k in ('scenario', 'task_id', 'strategy', 'events_sha256', 'variant'))
            exit_start, exit_end = int(c['parent_exit_start_ns']), int(c['parent_exit_end_ns'])
            assert int(c['checkpoint_pause_ns']) >= 100_000_000
            assert int(c['save_start_ns']) + int(c['create_ns']) + int(c['checkpoint_pause_ns']) <= exit_start
            assert exit_end - exit_start == int(c['parent_exit_ns']) > 0
            vms = set(c['restored_vms'].split('|'))
            assert len(vms) == int(c['physical_restores']) and not (vms & restored) and c['old_parent_vm'] not in vms
            assert len(vms) == (2 if r['strategy'] == 'oracle-tvcache' else 4)
            assert len(set(c['first_tool_events'].split('|'))) == len(vms)
            owner_restore = c['snapshot_event'] + ':restore'
            assert (c['fork_events'].split('|')[0] == owner_restore) == (r['strategy'] != 'beam-search')
            restored.update(vms)
            start, end, queue, request, reconnect, ready, tool, finish, latency, disks = (
                numbers(c, k) for k in ('restore_start_ns', 'restore_end_ns', 'vm_queue_ns', 'restore_request_ns',
                                        'reconnect_ns', 'executable_ready_ns', 'first_tool_ns', 'first_tool_end_ns',
                                        'restore_to_first_tool_ns', 'ram_diskseq'))
            for i in range(len(vms)):
                assert exit_end <= start[i] and 0 <= queue[i] and 0 < request[i] + reconnect[i] <= ready[i]
                assert start[i] + queue[i] + ready[i] <= end[i] <= finish[i] - tool[i] < finish[i] <= int(r['elapsed_ns'])
                assert latency[i] == finish[i] - start[i]
            # The BPO trunk finishes its own work before the three siblings launch.
            offset = int(r['strategy'] == 'bpo')
            if offset:
                assert finish[0] < min(start[1:]) and disks[0] != disks[1]
            assert len(set(disks[offset:])) == 1
            assert max(s + q for s, q in zip(start[offset:], queue[offset:])) < min(end[offset:])
        assert len(restored) == int(r['physical_restores']) == int(r['first_fork_tools'])


@pytest.mark.parametrize('task', TASKS)
def test_recompute_beam_winners_and_prefix_depths(task):
    name = task + '-beam'
    candidates = [c for c in table('candidates') if c['scenario'] == name]
    assert len(unique(candidates, 'branch')) == 32
    checks_expected = ({'api-view-box', 'gulp', 'same-font'} if task == 'pdf' else
                       {'ccomplexity', 'chelpers', 'cinvariants', 'global', 'readme'})
    tied = []
    parent = ''
    for depth in range(1, 9):
        wave = [c for c in candidates if int(c['depth']) == depth]
        assert len(wave) == 4 and all(c['parent'] == parent for c in wave)
        if depth == 8:
            assert all(c['action'] == 'TERMINAL' and c['termination'] == 'stop'
                       and not c['passed'] and json.loads(c['public_checks']) == {} for c in wave)
            rewards = {c['branch']: int(c['reward']) for c in wave}
            assert all(json.loads(r['rewards']) == rewards for r in table('metrics') if r['scenario'] == name)
            continue
        for c in wave:
            checks = json.loads(c['public_checks'])
            assert checks.keys() == checks_expected and set(checks.values()) <= {0, 1}
            assert int(c['passed']) == sum(checks.values()) and not c['reward']
        if len({c['passed'] for c in wave}) == 1:
            tied.append(depth)
        winner = min(wave, key=lambda c: (-int(c['passed']), int(c['branch'].split('-r')[1])))
        assert all(c['action'] == ('SELECT' if c is winner else 'PRUNE') for c in wave)
        parent = f"{winner['branch']}-{depth}"
        assert len([c for c in table('cuts') if c['scenario'] == name and c['checkpoint_id'] == parent]) == 3
    assert tied == ([1, 2, 3, 4, 5, 6, 7] if task == 'pdf' else [1, 2, 4, 5, 6, 7])
    refs = [r for r in table('prefixes') if r['scenario'] == task + '-tvcache']
    assert len(unique(refs, 'branch')) == 4
    assert all(int(r['shared_turns']) >= int(r['matched_turns']) == int(r['turns']) for r in refs)


def test_recompute_shared_artifacts_from_distinct_readers():
    artifacts = defaultdict(list)
    for a in table('artifacts'):
        artifacts[a['scenario'], a['checkpoint']].append(a)
    qualified = set()
    for (scenario, checkpoint), rows in artifacts.items():
        build, = [a for a in rows if a['role'] == 'build']
        readers = [a for a in rows if a['role'] == 'use']
        assert len(unique(readers, 'branch')) + 1 == len(rows)
        matches = Counter(d for a in readers for d in set(json.loads(a['sha256'])) & set(json.loads(build['sha256'])))
        shared = sorted(d for d, count in matches.items() if count >= 2)
        if shared:
            qualified.add((scenario, checkpoint))
        assert all(json.loads(a['shared_sha256']) == shared and a['qualified'] == str(bool(shared)) for a in rows)
        saves = [c for c in table('cuts') if c['scenario'] == scenario and c['checkpoint_id'] == checkpoint]
        assert {c['variant'] for c in saves} == set('ASC')
        for c in saves:
            eligible = c['restored_branches'].split('|')[int(c['strategy'] == 'bpo'):]
            assert all(a['branch'] in eligible for a in readers)
    assert len(qualified) == 6
    assert qualified == {(g['scenario'], cut) for g in table('graphs') for cut in json.loads(g['qualified_cuts'])}
