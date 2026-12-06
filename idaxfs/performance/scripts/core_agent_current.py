#!/usr/bin/env python3
"""Append the accepted Round 3 measurements to the published matrix tables."""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import statistics

from core_agent_report import DATA, ROOT, integral, measured
from rl_rollout_report import artifact, audit

MATRIX = 'matrix-20261202'
PREVIOUS = 'round3-baseline'
CURRENT = 'round3-current'
CASES = [('sphinx-7590', 'grpo'), ('xarray-6992', 'grpo'), ('xarray-6992', 'bpo')]


def read_csv(name):
    with (DATA/name).open() as stream:
        return list(csv.DictReader(stream))


def write_csv(name, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with (DATA/name).open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def sample(path, series, system):
    data = json.loads(path.read_text())
    checked = audit(path, data)
    assert len(data['leaves']) == 7
    actions, snapshots = data['actions'], data['snapshots']
    children = [c for group in data['restore_groups'] for c in group['children']]
    phases = {p['name']: p for p in data['phases']}
    before, after = phases['execution-start'], phases['execution-complete']
    points = sorted((json.loads(line) for line in path.with_name(path.stem+'-trend.jsonl').read_text().splitlines()), key=lambda p: p['ns'])
    cache = data['memory']['file_cache']
    assert cache['classification'] == 'regular_file'
    assert all(v['absent_host_ptes'] == 0 for v in cache['instances'])
    cpu = json.loads(path.parents[1].with_name(path.parents[1].name+'-cpu.json').read_text())
    assert cpu['frequency_khz'] == 2800000
    assert not data['configuration']['io_trace']
    row = dict(series=series, rollout_count=7, task=data['task'], strategy=data['strategy'],
        system=system, raw_path=str(path.relative_to(ROOT)),
        tools_sum_ms=sum(a['host_ns'] for a in actions)/1e6,
        tools_cpu_sum_ms=sum(a['tool']['user_ns']+a['tool']['system_ns'] for a in actions)/1e6,
        task_wall_ms=(data['end_ns']-data['start_ns'])/1e6,
        sandbox_cpu_core_s=(after['cpu']['usage_usec']-before['cpu']['usage_usec'])/1e6,
        pfn_union_mib=data['memory']['expanded_physical_union_bytes']/(1 << 20),
        execution_peak_mib=after['cgroup_peak_bytes']/(1 << 20),
        execution_gib_seconds=integral(points, data['start_ns'], data['end_ns']),
        file_data_cache_union_mib=cache['file_data_cache_union_bytes']/(1 << 20))
    if snapshots:
        for metric, key in [('checkpoint_sum_ms', 'checkpoint_ns'), ('save_total_sum_ms', 'save_ns')]:
            row[metric] = sum(s[key] for s in snapshots)/1e6
        for metric, key in [('checkpoint_pause_sum_ms', 'pause_ns'),
                            ('checkpoint_freeze_sum_ms', 'freeze_ns'),
                            ('checkpoint_backend_sum_ms', 'backend_ns'),
                            ('checkpoint_durable_sum_ms', 'durable_ns')]:
            row[metric] = sum(s['checkpoint'][key] for s in snapshots)/1e6
        row['checkpoint_handoff_sum_ms'] = sum(s['checkpoint'].get('handoff', {}).get('fanout', {}).get('elapsed_ns', 0) for s in snapshots)/1e6
        row['checkpoint_block_gc_sum_ms'] = sum(s['checkpoint'].get('block_gc', {}).get('elapsed_ns', 0) for s in snapshots)/1e6
        row['restore_mean_ms'] = statistics.mean(c['ready_ns'] for c in children)/1e6
        row['restore_max_ms'] = max(c['ready_ns'] for c in children)/1e6
    commands = {(a['role'], a['segment'], a['step']): a['command'] for a in actions}
    files = {role: artifact(path.with_name(leaf['artifact'])) for role, leaf in data['leaves'].items()}
    return row, checked, commands, files


def update(root):
    rows, checks, references = [], [], {}
    series_config = {}
    for series, phase in [(PREVIOUS, 'baseline'), (CURRENT, 'scoped')]:
        sources = []
        for task in ['sphinx', 'xarray']:
            directory = root/f'{phase}-{task}'
            suite = json.loads((directory/'suite.json').read_text())
            assert all(job['returncode'] == 0 for job in suite['jobs'])
            for path, system, _ in measured(directory, 'normal'):
                row, checked, commands, files = sample(path, series, system)
                key = row['task'], row['strategy']
                assert key in CASES
                if key in references:
                    assert references[key] == (commands, files), path
                else:
                    references[key] = commands, files
                rows.append(row)
                checks.append(dict(series=series, **checked, commands_equal=True,
                                   terminal_files=len(files), bytes_equal=True))
                sources.append(row['raw_path'])
        assert len(sources) == 12
        series_config[series] = dict(date='2026-12-04', status='complete',
            implementation='build/idax-round3/'+phase, normal_samples=12, traced_samples=0,
            cases=[dict(task=t, strategy=s, rollout_count=7) for t, s in CASES],
            repetitions_per_system=2, sources=sources,
            handoff_source_only=True, handoff_lazy_windows=phase == 'scoped', window_eager_prefault=True)
    identity = ['series', 'rollout_count', 'task', 'strategy', 'system']
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[k] for k in identity)].append(row)
    summary = [dict(r, series=MATRIX) for r in read_csv('summary.csv') if r.get('series', MATRIX) == MATRIX]
    for key, group in groups.items():
        assert len(group) == 2
        for metric in group[0].keys() - {*identity, 'raw_path'}:
            values = [r[metric] for r in group]
            summary.append(dict(zip(identity, key), metric=metric, n=len(values),
                median=statistics.median(values), minimum=min(values), maximum=max(values)))
    summary.sort(key=lambda r: (r['series'], int(r['rollout_count']), r['task'], r['strategy'], r['system'], r['metric']))
    coverage = [dict(r, series=MATRIX) for r in read_csv('coverage.csv') if r.get('series', MATRIX) == MATRIX]
    for series in [PREVIOUS, CURRENT]:
        for task, strategy in CASES:
            coverage.append(dict(series=series, task=task, strategy=strategy, rollout_count=7,
                overlaybd_samples=2, idax_samples=2, io_trace_samples=0, status='complete',
                tool_time_status='complete', checkpoint_status='complete' if strategy == 'bpo' else 'not_applicable',
                restore_status='complete' if strategy == 'bpo' else 'not_applicable', memory_status='complete',
                page_cache_status='complete', tool_cpu_status='complete', file_io_status='not_collected'))
    contract = json.loads((DATA/'contract.json').read_text())
    matrix = contract['series'][MATRIX] if 'series' in contract else contract
    updated = dict(schema_version=4, updated='2026-12-06',
        current_implementation=dict(snapshot='build/idax-round3/scoped',
            features=dict(handoff_source_only=True, handoff_lazy_windows=True, window_eager_prefault=True,
                          prefault_profile=False),
            report='improvement/round3/idax_round3_optimization_report.md'),
        aggregation_keys=identity+['metric'],
        resources=matrix['resources'],
        metric_families=matrix['metric_families'],
        checkpoint_boundaries=dict(checkpoint_sum_ms='controller checkpoint_ns, including post-pause BlockGC',
            checkpoint_pause_sum_ms='internal checkpoint.pause_ns',
            checkpoint_handoff_sum_ms='handoff.fanout.elapsed_ns, including policy entry and restoration',
            checkpoint_block_gc_sum_ms='reachability, unlink and directory fsync',
            save_total_sum_ms='complete durable RAM/device and disk snapshot save'),
        series={MATRIX: matrix, **series_config},
        current_validation=dict(normal_samples=24, terminal_file_groups=168, byte_comparison='pass',
            performance_unit_tests=141, unit_tests=68, rust_tests=29,
            kasan_stages=['smoke', 'startup-lifecycle', 'branch', 'checkpoint-faults'],
            evidence='results/idax-round3/scoped-kasan'))
    write_csv('summary.csv', summary)
    write_csv('coverage.csv', coverage)
    write_csv('current-samples.csv', rows)
    (DATA/'current-audit.json').write_text(json.dumps(checks, ensure_ascii=False, indent=2)+'\n')
    (DATA/'contract.json').write_text(json.dumps(updated, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps(dict(current_and_baseline_samples=len(rows), terminal_file_groups=sum(c['terminal_files'] for c in checks))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT/'results/idax-round3')
    update(parser.parse_args().root)
