#!/usr/bin/env python3
"""Run IDAX / OverlayBD real-task comparisons with four or seven rollouts."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

from experiment_support import ROOT, TASKS, STRATEGIES, attributes, save, verify_commands

IDAX = 'build/agent-performance/idax'


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--implementation', default=IDAX)
    p.add_argument('--counts', type=int, choices=[4, 7], nargs='+', default=[4, 7])
    p.add_argument('--tasks', choices=TASKS, nargs='+', default=TASKS)
    p.add_argument('--strategies', choices=STRATEGIES, nargs='+', default=STRATEGIES)
    p.add_argument('--pairs', type=int, default=2)
    p.add_argument('--io-trace', action='store_true')
    p.add_argument('--resume', action='store_true')
    args = p.parse_args()
    if args.pairs < 1:
        p.error('--pairs must be positive')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    config = dict(idax=args.implementation, counts=args.counts, tasks=args.tasks,
                  strategies=args.strategies, pairs=args.pairs, io_trace=args.io_trace,
                  inputs=[verify_commands(task) for task in args.tasks],
                  fixture=attributes(ROOT/'build/sparse-agent-lab-fixtures.ext4'),
                  frequency_khz=2800000)
    manifest = output/'suite.json'
    suite = json.loads(manifest.read_text()) if manifest.exists() else dict(configuration=config, jobs=[])
    if suite['configuration'] != config:
        raise ValueError('suite inputs or configuration changed')
    if suite['jobs'] and not args.resume:
        raise ValueError('select a fresh output directory or --resume')
    save(manifest, suite)
    for count in args.counts:
        for task in args.tasks:
            for strategy in args.strategies:
                for pair in range(1, args.pairs+1):
                    name = f'{count}-{task}-{strategy}-pair-{pair}'
                    if any(j['case'] == name and j.get('returncode') == 0 for j in suite['jobs']):
                        continue
                    case = output/name
                    if case.exists():
                        raise ValueError('incomplete run retained; use a fresh output: '+str(case))
                    order = ['overlaybd', 'idax'] if pair % 2 else ['idax', 'overlaybd']
                    command = [sys.executable, 'performance/scripts/demand_fanout_lab.py',
                        '--output', str(case), '--stage', 'agent-replay', '--agent-task', task,
                        '--agent-mode', strategy, '--rollout-count', str(count), '--systems', *order,
                        '--rounds', '1', '--implementation', 'idax='+args.implementation,
                        '--system-min-native-bytes', 'idax=0', '--min-native-bytes', '0',
                        '--fixture-disk', 'build/sparse-agent-lab-fixtures.ext4',
                        '--offline-catalog', 'build/agent-performance/offline/'+task,
                        '--reporting-order', '9', '--reclaim', 'inference', '--descriptors', 'trained',
                        '--source-policy', 'adaptive', '--dense-hint-bytes', '65536', '--hint-cache', 'on',
                        '--catalog-format', 'prepared-binary', '--omit-empty', '--source-bindings', 'envelope',
                        '--prepare-mode', 'off', '--fanout-pipeline', 'auto', '--ram-writeback', 'on',
                        '--catalog-retirement', 'auto', '--catalog-restore', 'reuse', '--cache-pages']
                    if args.io_trace:
                        command.append('--io-trace')
                    wrapped = [sys.executable, 'performance/scripts/lightweight_cpu.py',
                        '--record', str(case.with_name(name+'-cpu.json')), '--frequency-khz', '2800000',
                        '--', *command]
                    row = dict(case=name, count=count, task=task, strategy=strategy, pair=pair,
                               order=order, command=wrapped, start_ns=time.time_ns())
                    suite['jobs'].append(row)
                    save(manifest, suite)
                    print('start', name, order, flush=True)
                    with (output/(name+'-driver.log')).open('w') as stream:
                        row['returncode'] = subprocess.run(wrapped, cwd=ROOT, stdout=stream,
                                                          stderr=subprocess.STDOUT).returncode
                    row['end_ns'] = time.time_ns()
                    save(manifest, suite)
                    print('complete', name, row['returncode'], flush=True)
                    if row['returncode']:
                        raise SystemExit(row['returncode'])


if __name__ == '__main__':
    main()
