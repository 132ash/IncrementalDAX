#!/usr/bin/env python3
"""Run the key paired workloads; alternate system order between repeats."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--suite', choices=('read', 'write', 'checkpoint'), required=True)
    p.add_argument('--repeats', type=int, default=3)
    p.add_argument('--seconds', type=float, default=5)
    p.add_argument('--threads', default='1,16')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--kernel', type=Path, default=ROOT / 'build/kernel-basic/arch/x86/boot/bzImage')
    p.add_argument('--host', type=Path, default=ROOT / 'target/release')
    args = p.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    env = {k: v for k, v in os.environ.items() if not k.startswith('IDAX_BENCH_')}
    env.update(IDAX_BENCH_THREADS=args.threads, IDAX_BENCH_SECONDS=str(args.seconds),
               IDAX_BENCH_SUITE='read' if args.suite == 'checkpoint' else args.suite)
    records = []
    for repeat in range(args.repeats):
        systems = ['a14', 'overlaybd'] if repeat % 2 == 0 else ['overlaybd', 'a14']
        for system in systems:
            command = [sys.executable, 'benchmarks/run.py', '--systems', system,
                '--repeat', str(repeat), '--kernel', str(args.kernel.resolve()),
                '--control-bin', str((args.host / 'idax-control').resolve()),
                '--service-bin', str((args.host / 'idax-overlaybd').resolve()),
                '--output', str((args.output / system).resolve()),
                '--rounds', '3' if args.suite == 'checkpoint' else '1']
            if args.suite != 'checkpoint':
                command.append('--access')
            name = f'{system}-{repeat}'
            start = time.monotonic()
            print('START', args.suite, name, flush=True)
            with (args.output / f'{name}.log').open('x') as log:
                result = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
            records.append(dict(command=command, environment={k: v for k, v in env.items() if k.startswith('IDAX_BENCH_')},
                seconds=time.monotonic() - start, exit_code=result.returncode))
            (args.output / 'commands.json').write_text(json.dumps(records, indent=2) + '\n')
            print('FINISH', name, result.returncode, flush=True)
            result.check_returncode()


if __name__ == '__main__':
    main()
