#!/usr/bin/env python3
"""Run paired before/after benchmarks sequentially; no competing test VMs."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeats', type=int, default=2)
    parser.add_argument('--output', type=Path, default=ROOT / 'performance/results/matrix')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for repeat in range(args.repeats):
        for mib, pages, pattern in ((32, 8, 'sequential'), (32, 64, 'sequential'),
                (32, 256, 'sequential'), (128, 64, 'sequential'), (32, 64, 'scattered')):
            for mode in (('before', 'after') if repeat % 2 == 0 else ('after', 'before')):
                label = f'{mode}-{mib}m-{pages}p-{pattern}-{repeat}'
                with (args.output / f'{label}-host.log').open('w') as log:
                    subprocess.run([sys.executable, str(ROOT / 'performance/checkpoint_bench.py'),
                        '--mode', mode, '--mib', str(mib), '--pages', str(pages),
                        '--pattern', pattern, '--rounds', '3', '--repeat', str(repeat),
                        '--output', str(args.output)], stdout=log, stderr=subprocess.STDOUT, check=True)
                print(label, 'PASS', flush=True)
                if mode == 'before':
                    result = json.loads((args.output / f'{label}.json').read_text())
                    work = Path(result['work'])
                    for layout in ('log', 'hybrid'):
                        with (args.output / f'overlaybd-{mib}m-{pages}p-{pattern}-{repeat}-{layout}.json').open('w') as out:
                            subprocess.run([str(ROOT / 'target/release/checkpoint-storage-bench'),
                                str(work), str(work / f'overlaybd-{layout}'), layout], stdout=out, check=True)
    print('MATRIX_PASS', flush=True)


if __name__ == '__main__':
    main()
