#!/usr/bin/env python3
"""Matched real-KVM checkpoint measurements; boot/fixture/waits reported separately."""
import argparse
from collections import Counter, defaultdict
import fcntl
import importlib
import json
from pathlib import Path
import re
import shutil
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'steps/A9'))
import run as a9


def report(vm, marker):
    vm.wait(marker)
    return json.loads(next(s.split(marker + ' ', 1)[1] for s in reversed(vm.seen) if marker + ' ' in s))


class Profile:
    def __init__(self):
        self.ms, self.calls = defaultdict(float), Counter()

    def time(self, name, function, *args, **kwargs):
        start = time.perf_counter_ns()
        try:
            return function(*args, **kwargs)
        finally:
            self.ms[name] += (time.perf_counter_ns() - start) / 1e6
            self.calls[name] += 1


class TimedQMP:
    def __init__(self, actual):
        self.actual, self.profile = actual, Profile()

    def execute(self, name, args=None, fd=None):
        return self.profile.time(name, self.actual.execute, name, args, fd)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=('before', 'after'), required=True)
    p.add_argument('--mib', type=int, default=32)
    p.add_argument('--pages', type=int, default=64)
    p.add_argument('--pattern', choices=('sequential', 'scattered'), default='sequential')
    p.add_argument('--rounds', type=int, default=3)
    p.add_argument('--repeat', type=int, default=0)
    p.add_argument('--abort-once', action='store_true')
    p.add_argument('--output', type=Path, default=ROOT / 'performance/results')
    args = p.parse_args()
    baseline = ROOT / 'build/performance-baseline'
    if args.mode == 'before':
        sys.path.insert(0, str(baseline / 'linux/qemu'))
        del sys.modules['bindings']
        a9.BindingManager = importlib.import_module('bindings').BindingManager
    import checkpoint as cp
    if args.mode == 'after':
        from runtime_table import RuntimeTable
    label = f'{args.mode}-{args.mib}m-{args.pages}p-{args.pattern}-{args.repeat}'
    work = ROOT / 'runtime/runs' / f'perf-{time.time_ns()}'
    work.mkdir(parents=True)
    args.output.mkdir(parents=True, exist_ok=True)
    print(f'PERF artifacts: {work}', flush=True)
    with (ROOT / 'runtime/images/rootfs.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        manifest = a9.fixture(work, image_mib=args.mib, bench_pages=1024)
        upper = work / 'upper.data'
        with upper.open('xb') as f:
            f.truncate(args.mib << 20)
        vm = None
        try:
            vm = a9.VM(work, 'basic', a9.initrd(work, 'PERF', 'performance/guest_init.sh'),
                suite='PERF', drives=[upper],
                qemu_path=baseline / 'qemu-system-x86_64' if args.mode == 'before' else None,
                kernel_path=baseline / 'bzImage' if args.mode == 'before' else None)
            table = vm.manager.publish(manifest)
            runtime = RuntimeTable(table) if args.mode == 'after' else None
            a9.save(work / 'table1.json', table)
            a9.save(work / 'config.json', vars(args) | {'output': str(args.output)})
            qmp = TimedQMP(vm.qmp)
            original_durable, original_run = cp.durable, cp.subprocess.run
            original_publish, original_writers = cp.BindingManager.publish, cp.Checkpoint._writers_revoked
            profile = Profile()
            cp.durable = lambda *a, **kw: profile.time('durable', original_durable, *a, **kw)
            cp.subprocess.run = lambda *a, **kw: profile.time('storage', original_run, *a, **kw)
            cp.BindingManager.publish = lambda *a, **kw: profile.time('publish', original_publish, *a, **kw)
            cp.Checkpoint._writers_revoked = lambda *a, **kw: profile.time('writer_check', original_writers, *a, **kw)
            vm.qmp.execute('cont')
            base, rows = 'view1', []
            for generation in range(2, args.rounds + 2):
                prep = report(vm, 'PERF_PREPARED')
                assert prep['generation'] == generation
                profile = Profile()
                qmp.profile = Profile()
                # Same release-mode storage adapter in both cases: no storage
                # core algorithm changes in this performance optimization.
                ctl = cp.Checkpoint(work / 'checkpoint', qmp, manifest['catalog'],
                                    (baseline / 'idax-control-release' if args.mode == 'before' else
                                     ROOT / 'target/release/idax-control'), vm.process.pid)
                txn = profile.time('begin', ctl.begin, generation, base, upper, prep['changes'])
                a9.save(work / f'reserved-{generation}.json', {})
                assert report(vm, 'PERF_DETACHED') == generation
                delta = profile.time('commit', ctl.commit, txn)
                if runtime:
                    profile.time('runtime_update', runtime.apply, delta)
                else:
                    table = profile.time('runtime_update', cp.merge, table, delta)
                a9.save(work / f'install-{generation}.json', delta)
                row = report(vm, 'PERF_FINISHED')
                storage_manifest = json.loads((work / f'checkpoint/delta-{generation}.json').read_text())
                row['storage_ms'] = storage_manifest.get('storage_ms', {})
                row['host_ms'] = dict(profile.ms)
                row['host_calls'] = dict(profile.calls)
                row['qmp_ms'] = dict(qmp.profile.ms)
                row['qmp_calls'] = dict(qmp.profile.calls)
                profile.time('finish', ctl.finish, generation)
                row['finish_after_resume_ms'] = profile.ms['finish']
                if runtime:
                    table = profile.time('child_export', runtime.export)
                    row['child_export_after_resume_ms'] = profile.ms['child_export']
                row['bindings'] = len(vm.qmp.execute('x-query-idax'))
                row['body_copy_bytes'] = delta['body_copy_bytes']
                row['index_append_bytes'] = delta['index_append_bytes']
                row['operation_ms'] = sum(row[k] for k in
                    ('prepare_ms', 'dump_ms', 'detach_ms', 'install_ms', 'thaw_ms')) + sum(
                    row['host_ms'][k] for k in ('begin', 'commit', 'runtime_update'))
                rows.append(row)
                state = json.loads(txn.read_text())
                upper, base = Path(state['new_upper']), state['name']
                a9.save(work / f'finished-{generation}.json', {})
            vm.wait('PERF_DRAINED')
            assert all(b['refs'] == 0 for b in vm.qmp.execute('x-query-idax'))
            a9.save(work / 'done.json', {})
            vm.wait('PERF_GUEST_PASS')
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            assert vm.process.returncode == 0
            assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular', vm.log.read_text())
            a9.save(args.output / f'{label}.json', dict(result='PASS', config=vars(args) | {
                'output': str(args.output)}, rounds=rows, work=str(work)))
        finally:
            if vm:
                vm.close()
                shutil.copy2(vm.log, args.output / f'{label}-guest.log')


if __name__ == '__main__':
    main()
