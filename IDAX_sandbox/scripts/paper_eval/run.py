#!/usr/bin/env python3
"""Run E1 -> E2 -> E3 -> E4 serially; resume only completed, validated cells."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / 'results/paper-eval'
CELLS = [
    ('E1', 'xarray', 'e1_xarray.py'),
    ('E1', 'sphinx', 'e1_sphinx.py'),
    ('E1', 'prettier', 'e1_prettier.py'),
    ('E2', 'n1', 'e2_n1.py'),
    ('E2', 'n4', 'e2_n4.py'),
    ('E2', 'n7', 'e2_n7.py'),
    ('E3', 'generations', 'e3.py'),
    ('E4', 'ablations', 'e4.py'),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--only', choices=['E1', 'E2', 'E3', 'E4'])
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)
    for experiment, cell, script in CELLS:
        if args.only and experiment != args.only:
            continue
        output = RESULTS / experiment.lower() / cell / 'results'
        report = output / 'p4-lab.json'
        if report.exists() and not args.force:
            previous = json.loads(report.read_text())
            if previous.get('passed') and (ROOT / previous['run'] / 'result.json').is_file():
                print(f'SKIP completed {experiment}/{cell}', flush=True)
                continue
        output.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
        print(f'{stamp} START {experiment}/{cell}', flush=True)
        with (output / 'driver.log').open('a') as log:
            try:
                subprocess.run(['sudo', '-n', sys.executable, str(ROOT / 'scripts/benchmark.py'),
                                '--output-dir', str(output), '--test-script', 'scripts/paper_eval/' + script],
                               stdout=log, stderr=subprocess.STDOUT, check=True)
            finally:
                subprocess.run(['sudo', '-n', 'chown', '-R', f'{os.getuid()}:{os.getgid()}', str(output)], check=True)
        print(f'DONE {experiment}/{cell}', flush=True)


if __name__ == '__main__':
    main()
