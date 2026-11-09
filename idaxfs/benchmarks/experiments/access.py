#!/usr/bin/env python3
"""Configure the current read/write and sustained checkpoint workloads."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'benchmarks/support'))
os.environ['IDAX_BENCH_DIRECT_VERIFY'] = '1'
spec = importlib.util.spec_from_file_location('access_runner', ROOT / 'benchmarks/support/run.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kind', choices=('checkpoint', 'read', 'write'), required=True)
    parser.add_argument('--system', choices=('a14', 'overlaybd'), required=True)
    parser.add_argument('--seconds', type=float, default=3)
    parser.add_argument('--rounds', type=int, default=1)
    parser.add_argument('--threads', default='1,4,16')
    parser.add_argument('--sizes', default='4096,65536')
    parser.add_argument('--kernel-append', default='')
    parser.add_argument('--trajectory', choices=('none', 'sustained', 'burst'), default='none')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / 'workload.json').write_text(json.dumps(
        vars(args) | {'output': str(args.output)}, indent=2) + '\n')
    runner.SETTINGS.update(read_seconds=args.seconds,
        read_threads=list(map(int, args.threads.split(','))),
        read_sizes=list(map(int, args.sizes.split(','))), direct_verify=True,
        kernel_append='nokaslr ' + args.kernel_append,
        p09_suite='write' if args.kind == 'write' else 'read',
        cold_read=args.kind == 'read')
    original = runner.original_run_one

    def run(parent, manifest, options, system):
        os.sync()
        return original(parent, manifest, options, system)

    runner.original_run_one = run
    sys.argv = [__file__, '--systems', args.system, '--rounds', str(args.rounds),
        '--discard-verified-images', '--output', str(args.output)]
    if args.kind in ('read', 'write'):
        sys.argv.append('--access')
        if args.kind == 'read':
            sys.argv += ['--bench-pages', '16384']
    elif args.trajectory != 'none':
        sys.argv += ['--trajectory', args.trajectory, '--warmup-seconds', '20', '--epoch-seconds', '10']
    runner.main()


if __name__ == '__main__':
    main()
