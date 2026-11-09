#!/usr/bin/env python3
"""Run the remaining paired matrix serially, retaining failed attempts and provenance."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]


def plan(output, rounds, suites):
    tasks = []
    def add(name, entry, arguments, **labels):
        tasks.append(dict(name=name, **labels, command=[sys.executable, str(ROOT / 'benchmarks' / entry),
            *arguments, '--output', str(output / name)]))
    for repeat in range(rounds):
        systems = ['idax', 'overlaybd'] if repeat % 2 == 0 else ['overlaybd', 'idax']
        if 'cold-recheck' in suites:
            for layout in ('same', 'many'):
                for system in systems:
                    add(f'{repeat}-{system}-cold-recheck-{layout}', 'experiments/case.py',
                        ['--system', system, '--kind', 'read', '--cold-only', '--resource-detail',
                         *(['--core'] if layout == 'same' else [])],
                        suite='io', system=system, kind='read', layout=layout, repeat=repeat)
        if 'mixed-recheck' in suites:
            for layout in ('same', 'many'):
                for system in systems:
                    add(f'{repeat}-{system}-mixed-recheck-{layout}', 'experiments/case.py',
                        ['--system', system, '--kind', 'write', '--threads', '1,4,16', '--seconds', '3',
                         '--write-modes', '4,5,6,7,9', '--resource-detail', *(['--core'] if layout == 'same' else [])],
                        suite='io', system=system, kind='write', layout=layout, repeat=repeat)
            for system in systems:
                add(f'{repeat}-{system}-sync-recheck-same', 'experiments/write_case.py',
                    ['--system', system, '--suite', 'sync'], suite='sync', system=system, repeat=repeat)
        if 'io' in suites:
            for kind in ('read', 'write'):
                for layout in ('same', 'many'):
                    for system in systems:
                        add(f'{repeat}-{system}-{kind}-{layout}', 'experiments/case.py',
                            ['--system', system, '--kind', kind, '--threads', '1,4,16', '--seconds', '3',
                             '--write-modes', '4,5,6,7,9', '--resource-detail',
                             *(['--core'] if layout == 'same' else [])],
                            suite='io', system=system, kind=kind, layout=layout, repeat=repeat)
            for system in systems:
                add(f'{repeat}-{system}-sync', 'experiments/write_case.py',
                    ['--system', system, '--suite', 'sync'], suite='sync', system=system, repeat=repeat)
        if 'memory' in suites:
            for count in (1, 4):
                add(f'{repeat}-memory-{count}vm', 'experiments/memory.py',
                    ['--systems', ','.join(systems), '--vms', str(count), '--inplace-seal'],
                    suite='memory', repeat=repeat, vms=count)
        if 'checkpoint' in suites:
            for kind in ('small-prepared', 'small-immediate', 'large-prepared', 'large-immediate',
                         'mapped-prepared', 'mapped-immediate', 'sustained', 'burst'):
                for system in systems:
                    add(f'{repeat}-{system}-{kind}-durable', 'experiments/case.py',
                        ['--system', system, '--kind', kind, '--checkpoints', '2', '--resource-detail',
                         '--measure-copy', *(['--preserve-ept'] if system == 'idax' and kind not in ('sustained', 'burst') else []),
                         *(['--post-resume-seconds', '3'] if kind.endswith('immediate') else [])],
                        suite='checkpoint', system=system, kind=kind, completion='durable', repeat=repeat)
            for kind in ('large-immediate', 'mapped-immediate'):
                add(f'{repeat}-idax-{kind}-memory', 'experiments/case.py',
                    ['--system', 'idax', '--kind', kind, '--checkpoints', '2', '--completion-mode', 'memory',
                     '--post-resume-seconds', '3', '--measure-copy', '--resource-detail', '--next-fsync'],
                    suite='checkpoint', system='idax', kind=kind, completion='memory', repeat=repeat)
        if 'preparation' in suites:
            for percent in (0, 25, 50, 100):
                for consume in ((0,) if percent == 0 else (0, 25, 100)):
                    add(f'{repeat}-prepare-{percent}-consume-{consume}', 'experiments/memory.py',
                        ['--systems', 'idax', '--vms', '1', '--inplace-seal', '--prepare-percent', str(percent),
                         '--consume-percent', str(consume)], suite='preparation', repeat=repeat)
            for action in ('cancel', 'unmap', 'punch', 'truncate', 'pressure'):
                add(f'{repeat}-prepare-release-{action}', 'experiments/memory.py',
                    ['--systems', 'idax', '--vms', '1', '--inplace-seal', '--prepare-percent', '100',
                     '--consume-percent', '25', '--release-action', action], suite='preparation', repeat=repeat)
        if 'ablations' in suites:
            for variant in ('pool-range', 'unmapped', 'empty-ptes', 'pool-huge-unmapped', 'pool-huge-empty-ptes'):
                for size in (4096, 65536, 262144):
                    for system in systems:
                        if variant.startswith('pool-') and system != 'idax':
                            continue
                        add(f'{repeat}-{system}-{variant}-{size}', 'experiments/write_case.py',
                            ['--system', system, '--variant', variant, '--write-bytes', str(size)],
                            suite='ablation', system=system, variant=variant, size=size, repeat=repeat)
    if 'diagnostics' in suites:
        for system, variant in (('idax', 'pool-huge'), ('idax', 'hot'), ('overlaybd', 'mapped'), ('overlaybd', 'hot')):
            add(f'diag-latencies-{system}-{variant}', 'experiments/write_case.py',
                ['--system', system, '--variant', variant, '--latencies'],
                suite='diagnostic', system=system, variant=variant, diagnostic='latencies')
        for diagnostic in ('profile', 'mechanism', 'allocations'):
            variants = ('pool-huge', 'pool-huge-unmapped', 'hot') if diagnostic == 'profile' else ('pool-huge',)
            for variant in variants:
                for size in ((4096, 65536) if diagnostic != 'allocations' else (4096,)):
                    add(f'diag-{diagnostic}-{variant}-{size}', 'experiments/write_case.py',
                        ['--system', 'idax', '--variant', variant, '--write-bytes', str(size), '--'+diagnostic],
                        suite='diagnostic', system='idax', variant=variant, size=size, diagnostic=diagnostic)
        for system in ('idax', 'overlaybd'):
            for kind in ('read', 'write'):
                for layout in ('same', 'many'):
                    add(f'diag-{system}-{kind}' + ('-many' if layout == 'many' else ''), 'experiments/case.py',
                        ['--system', system, '--kind', kind, '--threads', '1,16', '--seconds', '3',
                         *(['--core'] if layout == 'same' else []), '--write-modes', '4,6,7,9', '--profile', '--resource-detail'],
                        suite='diagnostic', system=system, kind=kind, layout=layout, diagnostic='profile')
    return tasks


def preserve_and_clean(result, output):
    work = Path(result['work']).resolve()
    assert work.parent == ROOT / 'runtime/runs', work
    for path in work.rglob('*'):
        if path.is_file() and not path.is_symlink() and path.suffix in ('.json', '.jsonl', '.log') and path.stat().st_size <= 8 << 20:
            destination = output / 'runtime' / work.name / path.relative_to(work)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
    subprocess.run(['sudo', '-n', 'rm', '-rf', '--', str(work)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--suites', default='io,memory,checkpoint,preparation,ablations,diagnostics')
    parser.add_argument('--only', help='substring filter for validation/rechecks')
    parser.add_argument('--after-pid', type=int)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    output = args.output.resolve()
    suites = set(args.suites.split(','))
    if args.rounds < 1 or not suites <= {'io', 'memory', 'checkpoint', 'preparation', 'ablations', 'diagnostics', 'cold-recheck', 'mixed-recheck'}:
        parser.error('invalid rounds or suites')
    tasks = plan(output, args.rounds, suites)
    if args.only:
        tasks = [t for t in tasks if args.only in t['name']]
    if args.dry_run:
        print(json.dumps(tasks, indent=2))
        return
    output.mkdir(parents=True, exist_ok=True)
    plan_path = output / 'plan.json'
    planned = {t['name']: t for t in json.loads(plan_path.read_text())} if plan_path.exists() else {}
    planned.update({t['name']: t for t in tasks})
    plan_path.write_text(json.dumps(list(planned.values()), indent=2)+'\n')
    if args.after_pid:
        print('WAIT', args.after_pid, flush=True)
        while Path(f'/proc/{args.after_pid}').exists():
            time.sleep(2)
    records = output / 'commands.json'
    rows = json.loads(records.read_text()) if records.exists() else []
    env = dict(os.environ, IDAX_BLOCK_TRANSPORT='ublk', IDAX_HOST_WRITEBACK='shared', IDAX_METRICS_IO='1')
    for task in tasks:
        previous = next((r for r in reversed(rows) if r['name'] == task['name']), None)
        if previous and previous['exit_code'] == 0:
            assert previous['command'] == task['command']
            continue
        destination = output / task['name']
        if destination.exists():
            failed = output / 'attempts' / f'{task["name"]}-{time.time_ns()}'
            failed.parent.mkdir(exist_ok=True)
            destination.rename(failed)
            log = output / f'{task["name"]}.log'
            if log.exists():
                log.rename(failed / 'command.log')
        print('START', task['name'], flush=True)
        sources = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in (ROOT / 'benchmarks').rglob('*') if p.suffix in ('.py', '.c', '.h')}
        row = dict(task, start_ns=time.time_ns(), harness_sha256=sources,
            source_revision=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip())
        with (output / f'{task["name"]}.log').open('w') as log:
            completed = subprocess.run(task['command'], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        row.update(end_ns=time.time_ns(), exit_code=completed.returncode)
        if not completed.returncode:
            candidates = [json.loads(p.read_text()) for p in destination.glob('*.json')]
            results = [r for r in candidates if r.get('result') == 'PASS' and 'systems' in r]
            assert len(results) == 1, task['name']
            preserve_and_clean(results[0], output)
        rows.append(row)
        records.write_text(json.dumps(rows, indent=2)+'\n')
        print('PASS' if not completed.returncode else 'FAIL', task['name'], flush=True)
    if any(r['exit_code'] for r in rows if r is next(x for x in reversed(rows) if x['name'] == r['name'])):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
