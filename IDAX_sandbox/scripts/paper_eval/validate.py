#!/usr/bin/env python3
"""Audit measured evidence, delivery sizes, and restoration without content hashes."""
from datetime import datetime
import csv
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

from run import ROOT, RESULTS, CELLS


def main():
    checks = {}; rounds = 0; sampled_children = 0; integral_checks = []; pfn_evidence_checks = []
    excluded = json.loads((RESULTS / 'excluded_preflight.json').read_text())
    assert json.loads((RESULTS / 'excluded_preflight_host.json').read_text())['restored']
    for experiment, cell, _ in CELLS:
        directory = RESULTS / experiment.lower() / cell / 'results'
        compact = json.loads((directory / 'p4-lab.json').read_text())
        full_path = ROOT / compact['run'] / 'result.json'
        assert compact['run'] != excluded['raw_run'], 'excluded preflight must not enter final statistics'
        full = json.loads(full_path.read_text())
        assert compact['passed'] and full['passed'], (experiment, cell)
        expected = 6 if experiment in ('E1', 'E4') else 4
        assert len(full['runs']) == expected, (experiment, cell)
        rounds += expected
        host = json.loads((directory / 'benchmark-host.json').read_text())
        assert host['restored'] and host['requested_khz'] == 2000000 and host['ksm_during'] == 0
        assert all(v['scaling_min_freq'] == v['scaling_max_freq'] == '2000000' for v in host['configured'].values())
        for brief, row in zip(compact['runs'], full['runs']):
            assert brief['body_direct_io_verified'] and row['passed'] and row['cgroup_removed']
            assert not any(row['cleanup'].values()) and not row.get('cleanup_errors')
            if experiment == 'E2':
                assert row['cgroup_memory_events']['oom'] == row['cgroup_memory_events']['oom_kill'] == 0
            raw = full_path.parent / Path(row['raw_directory']).name
            if experiment in ('E1', 'E2'):
                with (raw / 'memory-current.csv').open() as stream:
                    points = [(int(r['monotonic_ns']), int(r['memory_current_bytes'])) for r in csv.DictReader(stream)]
                assert len(points) > 2 and all(b[0] > a[0] for a,b in zip(points, points[1:]))
                area = sum((b[0]-a[0]) / 1e9 * (a[1]+b[1]) / 2 for a,b in zip(points,points[1:])) / 2**30
                assert abs(area - row['cgroup_memory_integral_gib_s']) < 1e-6
                integral_checks.append(dict(experiment=experiment, cell=cell, mode=row['mode'], round=row['round'],
                    samples=len(points), max_gap_ms=max(b[0]-a[0] for a,b in zip(points,points[1:])) / 1e6))
            timeline = raw / 'fork-timeline.jsonl'
            events = [json.loads(line) for line in timeline.read_text().splitlines()] if timeline.exists() else []
            expected_children = sum(len(f['children']) for f in row['fork_intervals']) if row['mode'] == 'idax' else 0
            assert sum(e.get('event') == 'child_restore_windows' for e in events) == expected_children
            # The existing instrumentation records actual restore-ready budgets.
            for event in events:
                if event.get('event') == 'child_restore_windows':
                    assert event['budget_bytes'] == 131072 and event['prefault_bytes'] <= 131072
                    sampled_children += 1
            if experiment == 'E3':
                assert len(row['generations']) == 6
                assert all(g['sharing']['fully_shared_pages'] == g['sharing']['pages_per_child'] == 4096
                           for g in row['generations'])
                assert all(g['sharing']['file_pfn_union_bytes'] == 16 * 2**20
                           and g['sharing']['bytes_compared'] and g['sharing']['new_source_inode_verified']
                           and g['sharing']['ordinary_ram_pages_per_child'] == [0, 0]
                           for g in row['generations'])
                if row['gc_enabled']:
                    assert row['gc_passes'] and row['final_gc_unreclaimed_candidates'] == 0
                    assert len(row['final_gc_idle_passes']) == 2
                else:
                    assert row['final_drain_outside_measurement']['idle_passes']
                    assert row['final_gc_unreclaimed_candidates'] == 0
            if experiment == 'E4':
                assert row['all_probe_bytes_equal']
                if row['handoff_enabled']:
                    assert row['sharing']['fully_shared_pages'] == row['sharing']['pages_per_child'] == 8192
                    assert row['sharing']['file_pfn_union_bytes'] == 32 * 2**20
                    assert row['sharing']['new_source_inode_verified']
                else:
                    assert row['sharing']['ordinary_ram_pages_per_child'] == [8192, 8192, 8192]
                capture = next(c for c in row['capture_timings'] if c['operation'] == 'repository-snapshot')
                assert capture['ram_export']['zeroed_enabled'] == row['zeroed_enabled']
                assert capture['idax']['handoff_enabled'] == row['handoff_enabled']
                if not row['zeroed_enabled']:
                    assert capture['ram_export']['zero_pages'] == 0 and capture['ram_export']['detected_zero_pages'] > 0
            if experiment in ('E3', 'E4'):
                evidence = RESULTS / 'evidence' / experiment.lower() / f"r{row['round']}-{row['variant']}"
                targets = [(f'g{g["generation"]}', g['sharing']) for g in row['generations'] if g['generation'] in (1, 6)] if experiment == 'E3' else [('incremental', row['sharing'])]
                for label, expected in targets:
                    views = []
                    for path in sorted(evidence.glob(label + '-child-*.csv')):
                        with path.open() as stream:
                            pages = list(csv.DictReader(stream))
                        assert [int(p['offset']) for p in pages] == list(range(0, expected['pages_per_child'] * 4096, 4096))
                        views.append([int(p['host_pfn']) for p in pages])
                    assert len(views) == expected['child_count']
                    union = {pfn for pages in views for pfn in pages}
                    shared = sum(len(set(pfns)) == 1 for pfns in zip(*views))
                    assert len(union) * 4096 == expected['file_pfn_union_bytes']
                    assert shared == expected['fully_shared_pages']
                    pfn_evidence_checks.append(dict(experiment=experiment, round=row['round'], variant=row['variant'],
                        generation=label, children=len(views), pages_per_child=expected['pages_per_child'],
                        union_bytes=len(union) * 4096, fully_shared_pages=shared))
            if experiment == 'E1':
                assert row['tool_command_count'] == (84 if cell == 'prettier' else 104)
        if experiment in ('E1', 'E2'):
            assert all(full['equivalence'][key] for key in ('all_branch_patches_byte_equal', 'tool_exit_codes_equal', 'test_counts_equal'))
            assert full['equivalence']['test_outcomes'], 'test count extraction must be nonempty'
        if experiment == 'E4':
            assert full['all_branch_patches_byte_equal'] and full['tool_exit_codes_equal'] and full['test_counts_equal']
            assert full['test_outcomes'], 'test count extraction must be nonempty'
        checks[f'{experiment}/{cell}'] = dict(passed=True, runs=expected, host_restored=True)
    repo = ROOT.parent
    spec = importlib.util.spec_from_file_location('checker', repo / 'idaxfs/scripts/check_git_contents.py')
    checker = importlib.util.module_from_spec(spec); spec.loader.exec_module(checker)
    # Audit the same publishable tree before staging, after staging, and after
    # committing. A clean checkout still contains the measured deliverables.
    paths = subprocess.check_output(['git', '-C', str(repo), 'ls-files', '--cached', '--others',
                                     '--exclude-standard', '-z', '--', 'IDAX_sandbox/']).decode().split('\0')
    deliverables = [p for p in set(paths) if p.startswith('IDAX_sandbox/') and (repo / p).is_file()]
    violations = [dict(path=p, size=(repo / p).stat().st_size, reason=checker.excluded(p)) for p in deliverables
                  if (repo / p).stat().st_size >= 1 << 20 or checker.excluded(p)]
    assert not violations, violations
    history = json.loads(subprocess.check_output([sys.executable, str(repo / 'idaxfs/scripts/check_git_contents.py'), '--all-history'], text=True))
    assert history['violations'] == 0
    for path in (ROOT / 'scripts/paper_eval').glob('*.py'):
        compile(path.read_bytes(), str(path), 'exec')
    subprocess.run(['git', '-C', str(repo), 'diff', '--check'], check=True)
    subprocess.run([sys.executable, str(ROOT / 'scripts/paper_eval/test_replay.py')], check=True)
    processes = []
    for p in Path('/proc').glob('[0-9]*'):
        try:
            args = (p / 'cmdline').read_bytes().split(b'\0')
            if str(ROOT).encode() not in b' '.join(args):
                continue
            name = Path(os.fsdecode(args[0])).name
            if name in ('qemu-system-x86_64', 'server', 'firecracker', 'idax-native') or any(a.endswith(b'/scripts/broker.py') for a in args):
                processes.append(int(p.name))
        except (OSError, ValueError):
            continue
    mounts = [s for s in Path('/proc/self/mountinfo').read_text().splitlines() if str(ROOT) in s or '/tmp/idax-m1-shao' in s]
    host = json.loads((RESULTS / 'e1/xarray/results/benchmark-host.json').read_text())
    policies_ok = all((Path(p) / key).read_text().strip() == value for p, values in host['policies'].items() for key,value in values.items())
    ksm_ok = Path('/sys/kernel/mm/ksm/run').read_text().strip() == host['ksm_before']
    containers = subprocess.check_output(['docker', 'ps', '--filter', 'name=^idax-m1-registry$', '--format', '{{.Names}}'], text=True).splitlines()
    cleanup = dict(owned_processes=processes, owned_mounts=mounts, running_registry=containers,
                   lab_directories=[str(p) for p in (ROOT / 'runtime').glob('lab-*')],
                   ublk_devices=[str(p) for p in Path('/dev').glob('ublkb*')], frequency_restored=policies_ok, ksm_restored=ksm_ok)
    cleanup['passed'] = not any(cleanup[k] for k in ('owned_processes', 'owned_mounts', 'running_registry', 'lab_directories', 'ublk_devices')) and policies_ok and ksm_ok
    (RESULTS / 'cleanup.json').write_text(json.dumps(cleanup, indent=2) + '\n')
    assert cleanup['passed'], cleanup
    build = (ROOT / 'runtime/paper-agentenv-build.log').read_text()
    tests = (ROOT / 'runtime/paper-ram-tests.log').read_text()
    assert 'Finished `release`' in build and 'test result: ok. 4 passed' in tests
    value = dict(recorded_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(), passed=True,
                 experiment_cells=checks, total_runs=rounds, restore_budget_children=sampled_children,
                 memory_integral_audit=integral_checks, agentenv_build=True, ram_mapping_tests=4,
                 published_pfn_evidence_audit=pfn_evidence_checks,
                 replay_pipeline_tests=4, excluded_preflight_runs=6,
                 git_history=history, deliverables=dict(scope='tracked and untracked publishable IDAX_sandbox files',
                     count=len(deliverables), largest_bytes=max((repo/p).stat().st_size for p in deliverables), violations=[]),
                 cleanup=True, inherited_checks=['unchanged kernel/tools M1 P0/P1/P2/P3', 'native durable FLUSH/FUA'],
                 evidence_limits=['GC is image-cache GC; native live bindings may retain lineage',
                                  'No maximum-density saturation run', 'Round 4 Single-Flight data not present / not ported'])
    # Include the two audit artifacts created by this invocation itself.
    for name in ('cleanup.json', 'validation.json'):
        path = str((RESULTS / name).relative_to(repo))
        if path not in deliverables:
            deliverables.append(path)
        assert not checker.excluded(path)
    value['deliverables']['count'] = len(deliverables)
    payload = json.dumps(value, indent=2) + '\n'
    sizes = [(repo / path).stat().st_size for path in deliverables if (repo / path).is_file()]
    value['deliverables']['largest_bytes'] = max(*sizes, len(payload.encode()))
    payload = json.dumps(value, indent=2) + '\n'
    assert max(*sizes, len(payload.encode())) < 1 << 20
    (RESULTS / 'validation.json').write_text(payload)
    print(json.dumps(value, indent=2))


if __name__ == '__main__':
    main()
