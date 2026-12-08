"""Shared laboratory instrumentation, keeping the M1.5 observer and lifecycle."""
import concurrent.futures
import json
import os
from pathlib import Path
import re
import sys
import tarfile
import threading
import time

ROOT = Path('/mnt/IDAX_sandbox')
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT / 'scripts')]
import p4
from lifecycle import processes, cleanup_wait, native_server_fds


def segment(instance, name, branch):
    result = json.loads(p4.cli('exec', instance['sid'], '--', 'env', 'IDAX_REPLAY_DRAIN_HEAD=1',
                               '/usr/bin/python3', '/run/idax-replay.py', name, branch))
    print(json.dumps(dict(branch=branch, segment=name, wall_ns=result['wall_ns'])), flush=True)
    return result


p4.segment = segment


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


def select_task(task):
    directory = ROOT / 'build/workload/tasks' / task
    identity = json.loads((directory / 'identity.json').read_text())
    graph = json.loads((directory / 'trace/rollouts.json').read_text())
    p4.IMAGE = identity['image']
    p4.TRACE = directory / 'trace'
    def install(instance):
        bundle = directory / 'replay.tar'
        if not bundle.exists():
            with tarfile.open(bundle, 'w') as archive:
                archive.add(p4.TRACE, arcname='idax-trace')
                archive.add(ROOT / 'src/measure/agent_replay.py', arcname='idax-replay.py')
                archive.add(ROOT / 'build/workload/agent_cache.py', arcname='agent_cache.py')
        p4.cli('upload', instance['sid'], str(bundle), '/run/replay.tar')
        p4.cli('exec', instance['sid'], '--', 'bash', '-c', 'tar -C /run -xf /run/replay.tar; rm /run/replay.tar')
        assert p4.cli('exec', instance['sid'], '--', 'git', '-C', '/testbed', 'rev-parse', 'HEAD') == identity['base_commit']
    p4.install_trace = install
    return identity, graph


class MemoryIntegral:
    """memory.current at 50 ms; integration includes lifecycle/observation overhead."""
    def __init__(self, cgroup, output):
        self.cgroup, self.output = cgroup, output
        self.done = threading.Event()
        self.rows = []

    def sample(self):
        self.rows.append((time.monotonic_ns(), int((self.cgroup / 'memory.current').read_text())))

    def loop(self):
        while not self.done.wait(.05):
            self.sample()

    def start(self):
        self.sample()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.done.set()
        self.thread.join()
        self.sample()
        with (self.output / 'memory-current.csv').open('w') as stream:
            stream.write('monotonic_ns,memory_current_bytes\n')
            for t, value in self.rows:
                stream.write(f'{t},{value}\n')
        area = sum((b[0] - a[0]) / 1e9 * (a[1] + b[1]) / 2 for a, b in zip(self.rows, self.rows[1:]))
        return dict(cgroup_memory_integral_gib_s=area / 2**30,
                    memory_integral_duration_s=(self.rows[-1][0] - self.rows[0][0]) / 1e9,
                    memory_integral_samples=len(self.rows), memory_integral_interval_ms=50,
                    memory_integral_scope='start call through final task observation; includes trace upload, PFN sampling and early-branch retirement; excludes final downloads/cleanup')


def snapshot_artifacts():
    rows = []
    for path in p4.WORK.glob('managed-snapshots/**/capture-timing.json'):
        row = json.loads(path.read_text())
        row['path'] = str(path)
        exports = list(path.parent.glob('**/ram-export.json'))
        if exports:
            ram = json.loads(exports[0].read_text())
            row['ram_export'] = {k: v for k, v in ram.items() if k != 'ranges'}
            files = [exports[0].parent / 'overlaybd.commit']
            assert files[0].is_file(), 'RAM delta artifact missing'
            row['ram_layer_logical_bytes'] = sum(p.stat().st_size for p in files)
            row['ram_layer_allocated_bytes'] = sum(p.stat().st_blocks * 512 for p in files)
        rows.append(row)
    return rows


def observe(active, cgroup, output, label):
    sample = p4.observe(active, cgroup, output, label)
    sample['monotonic_ns'] = time.monotonic_ns()
    sample['sandbox_count'] = len(active)
    return sample


def finish_record(record, cgroup):
    record.setdefault('capture_timings', snapshot_artifacts())
    record['tool_wall_seconds'] = sum(r['wall_ns'] for r in record['actions']) / 1e9
    record['tool_cpu_seconds'] = sum(r['cpu_seconds'] for r in record['actions'])
    record['tool_command_count'] = sum(len(r['actions']) for r in record['actions'])
    record['cgroup_memory_peak_bytes'] = int((cgroup / 'memory.peak').read_text())
    record['cgroup_memory_events'] = {line.split()[0]: int(line.split()[1])
                                      for line in (cgroup / 'memory.events').read_text().splitlines()}
    for key in ('physical_union_bytes', 'file_cache_union_bytes'):
        record[key] = max(r[key] for r in record['observations'])


def capture_after(record, before, operation):
    captures = [r for r in snapshot_artifacts() if r['path'] not in before]
    assert len(captures) == 1, (operation, [r['path'] for r in captures])
    captures[0]['operation'] = operation
    record.setdefault('capture_timings', []).extend(captures)
    return captures[0]


def run_graph(mode, round_number, output, graph, scaling=None, snapshot_before_late=True, prefix_check=None):
    cgroup = Path('/sys/fs/cgroup') / f'idax-paper-{mode}-{round_number}'
    cgroup.mkdir()
    os.environ['IDAX_FORK_TIMELINE'] = str(output / 'fork-timeline.jsonl')
    server, log = p4.start_service(mode, output, cgroup)
    before, devices, fds = processes(), set(Path('/dev').glob('ublkb*')), native_server_fds()
    owned = []
    record = dict(mode=mode, round=round_number, actions=[], observations=[], fork_ns=[], fork_intervals=[],
                  passed=False, concurrent_sandboxes=scaling or 4, vsock_reconnect='fast', restore_prefault_budget_bytes=131072)
    monitor = MemoryIntegral(cgroup, output)
    monitoring = False
    try:
        monitor.start(); monitoring = True
        started = time.monotonic_ns(); parent = p4.start(); owned.append(parent)
        record['start_ns'] = time.monotonic_ns() - started
        p4.install_trace(parent)
        for name in graph['backbone'][:2]:
            record['actions'].append(p4.segment(parent, name, 'backbone'))
        if prefix_check is not None:prefix_check(record,parent,output)
        record['observations'].append(observe([parent], cgroup, output, 'prefix'))
        if scaling is not None:
            children = []
            if scaling > 1:
                captures_before = {r['path'] for r in snapshot_artifacts()}
                started = time.monotonic_ns()
                response = p4.http('/sandboxes/' + parent['sid'] + '/fork', {'count': scaling - 1})
                ended = time.monotonic_ns()
                children = [p4.locate(r['sandbox']['sandboxID']) for r in response if r.get('sandbox')]
                owned.extend(children)
                assert len(children) == scaling - 1, response
                record['fork_ns'].append(ended - started)
                capture_after(record, captures_before, 'scale-fork')
                record['fork_intervals'].append(dict(generation='scale', start_ns=started, end_ns=ended,
                    parent_work=str(parent['work']), children=[str(c['work']) for c in children]))
            active = [parent, *children]
            record['observations'].append(observe(active, cgroup, output, 'fork-ready'))
            def branch_run(index):
                branch = 'backbone' if index == 0 else f'worker_{index}'
                return [p4.segment(active[index], name, branch) for name in graph['backbone'][2:]]
            with concurrent.futures.ThreadPoolExecutor(max_workers=scaling) as pool:
                for results in pool.map(branch_run, range(scaling)):
                    record['actions'].extend(results)
            record['observations'].append(observe(active, cgroup, output, 'tasks-complete'))
            record.update(monitor.stop()); monitoring = False
            for index, instance in enumerate(active):
                p4.collect(instance, output, 'backbone' if index == 0 else f'worker_{index}')
        else:
            for generation in ('early', 'late'):
                if generation == 'late' and snapshot_before_late:
                    captures_before = {r['path'] for r in snapshot_artifacts()}
                    started = time.monotonic_ns()
                    record['snapshot'] = p4.cli('snapshot', 'create', parent['sid']).splitlines()[0].split()[-1]
                    record['snapshot_ns'] = time.monotonic_ns() - started
                    capture_after(record, captures_before, 'repository-snapshot')
                captures_before = {r['path'] for r in snapshot_artifacts()}
                started = time.monotonic_ns()
                response = p4.http('/sandboxes/' + parent['sid'] + '/fork', {'count': 3})
                ended = time.monotonic_ns()
                record['fork_ns'].append(ended - started)
                capture_after(record, captures_before, generation + '-fork')
                children = [p4.locate(r['sandbox']['sandboxID']) for r in response if r.get('sandbox')]
                owned.extend(children)
                assert len(children) == 3, response
                record['fork_intervals'].append(dict(generation=generation, start_ns=started, end_ns=ended,
                    parent_work=str(parent['work']), children=[str(c['work']) for c in children]))
                active = [parent, *children]
                record['observations'].append(observe(active, cgroup, output, generation + '-fork-ready'))
                def branch_run(index):
                    branch = 'backbone' if index == 0 else f'{generation}_{index}'
                    if index == 0:
                        names = graph['backbone'][2:4] if generation == 'early' else graph['backbone'][4:]
                    else:
                        names = graph[branch][2 if generation == 'early' else 4:]
                    return [p4.segment(active[index], name, branch) for name in names]
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    for results in pool.map(branch_run, range(4)):
                        record['actions'].extend(results)
                record['observations'].append(observe(active, cgroup, output, generation + '-tasks-complete'))
                if generation == 'late':
                    record.update(monitor.stop()); monitoring = False
                for index, child in enumerate(children, 1):
                    p4.collect(child, output, f'{generation}_{index}')
                    p4.cli('delete', child['sid']); owned.remove(child)
            p4.collect(parent, output, 'backbone')
        finish_record(record, cgroup)
        record['passed'] = True
    except Exception as error:
        record['error'] = repr(error)
        raise
    finally:
        if monitoring:
            record.update(monitor.stop())
        for instance in owned:
            try:
                p4.cli('delete', instance['sid'])
            except Exception as error:
                record.setdefault('cleanup_errors', []).append(str(error))
        record['cleanup'] = cleanup_wait(before, devices)
        record['cleanup']['new_native_server_fds'] = [r for r in native_server_fds() if r not in fds]
        if any(record['cleanup'].values()) or record.get('cleanup_errors'):
            record['passed'] = False
        p4.stop_service(server, log, cgroup)
        cgroup.rmdir()
        record['cgroup_removed'] = not cgroup.exists()
        save(output / 'result.json', record)
    return record


def test_outcomes(directory):
    """Compare pytest/Jest counts, excluding durations and nondeterministic order."""
    outcomes = {}
    for path in sorted(directory.glob('*/results.tar')):
        with tarfile.open(path) as archive:
            for member in archive.getmembers():
                if not member.isfile() or not member.name.endswith(('.stdout', '.stderr')):
                    continue
                text = archive.extractfile(member).read().decode(errors='replace')
                text = re.sub(r'\x1b\[[0-9;]*m', '', text)
                counts = re.findall(r'\b(\d+) (passed|failed|skipped|deselected|xfailed|xpassed|errors?|warnings?)\b', text)
                jest = [line.strip() for line in text.splitlines() if line.startswith(('Test Suites:', 'Tests:', 'Snapshots:'))]
                if counts or jest:
                    outcomes[path.parent.name + '/' + member.name] = dict(counts=counts, jest=jest)
    return outcomes


def equivalence(paths, runs, branches):
    reference = paths[0]
    for branch in branches:
        expected = (reference / branch / 'patch.diff').read_bytes()
        assert expected, 'empty patch: ' + branch
        for path in paths[1:]:
            assert (path / branch / 'patch.diff').read_bytes() == expected, ('patch mismatch', path, branch)
    def codes(run):
        return {(a['branch'], a['segment']): [s['exit_code'] for s in a['actions']] for a in run['actions']}
    for run in runs[1:]:
        assert codes(run) == codes(runs[0]), 'exit-code vector differs'
    outcomes = test_outcomes(reference)
    for path in paths[1:]:
        assert test_outcomes(path) == outcomes, ('test counts differ', path)
    return dict(all_branch_patches_byte_equal=True, tool_exit_codes_equal=True, test_counts_equal=True,
                branches=branches, test_outcomes=outcomes)


def matrix(experiment, task, rounds=3, scaling=None):
    os.environ['IDAX_VSOCK_RECONNECT'] = 'fast'
    os.environ['IDAX_RESTORE_PREFAULT_BYTES'] = '131072'
    os.environ.update(IDAX_IMAGE_GC='off', IDAX_RAM_ZEROED='on', IDAX_CAPTURE_HANDOFF='on')
    identity, graph = select_task(task)
    root = ROOT / 'results/runs' / (experiment.lower() + '-' + task + '-' + time.strftime('%Y%m%d-%H%M%S', time.gmtime()))
    root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report = dict(phase=experiment, task=task, identity=identity, passed=False,
                  replay_policy='Frozen commands; head drains remaining pipe input; pipefail and all exit codes retained',
                  run=str(root.relative_to(ROOT)), concurrent_sandboxes=scaling or 4, runs=[])
    paths = []
    try:
        for mode in ('overlaybd', 'idax'):
            path = root / ('warm-' + mode); path.mkdir(); p4.warm(mode, path)
        for n in range(1, rounds + 1):
            for mode in (('overlaybd', 'idax') if n % 2 else ('idax', 'overlaybd')):
                p4.clear_owned_snapshots(); os.sync(); Path('/proc/sys/vm/drop_caches').write_text('3')
                path = root / f'r{n}-{mode}'; path.mkdir(); paths.append(path)
                print(f'PAPER_START {experiment} {task} concurrency={scaling or 4} round={n} {mode}', flush=True)
                row = run_graph(mode, n, path, graph, scaling=scaling)
                row['raw_directory'] = str(path.relative_to(ROOT))
                report['runs'].append(row)
                save(root / 'result.json', report)
                print(f'PAPER_DONE {experiment} {task} round={n} {mode}', flush=True)
        branches = (['backbone'] + [f'worker_{i}' for i in range(1, scaling)]) if scaling else list(graph)
        report['equivalence'] = equivalence(paths, report['runs'], branches)
        report['passed'] = all(r['passed'] for r in report['runs'])
    except Exception as error:
        report['error'] = repr(error)
        raise
    finally:
        save(root / 'result.json', report)
        save(ROOT / 'results/p4.json', report)
        print(json.dumps({k: v for k, v in report.items() if k not in ('runs', 'equivalence')}), flush=True)
    return report
