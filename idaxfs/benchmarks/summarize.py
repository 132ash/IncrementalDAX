#!/usr/bin/env python3
"""Regenerate the current tables and figure from consolidated evidence."""
import argparse
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / 'performance/12-checkpoint-fsync'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=REPORT / 'evidence/measurements.tar.xz')
    parser.add_argument('--output', type=Path, default=REPORT)
    args = parser.parse_args()
    summary = args.output / 'evidence/summary.json'
    subprocess.run([sys.executable, REPORT / 'summarize.py', args.input, '--output', summary], check=True)
    subprocess.run([sys.executable, REPORT / 'render.py', summary,
                    '--output', args.output / 'TABLES.md'], check=True)
    subprocess.run([sys.executable, REPORT / 'plot.py', args.input,
                    '--output', args.output / 'writeback.svg'], check=True)


if __name__ == '__main__':
    main()
