#!/usr/bin/env python3
"""Save and restore the governors of CPUs used by the filesystem measurements."""
import argparse
import json
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('performance', 'restore'))
    parser.add_argument('--state', type=Path, default=Path('build/benchmark-frequency.json'))
    args = parser.parse_args()
    if args.mode == 'performance' and not args.state.exists():
        policies = {str((Path(f'/sys/devices/system/cpu/cpu{cpu}/cpufreq') /
                         'scaling_governor').resolve()) for cpu in range(2, 44, 2)}
        args.state.write_text(json.dumps({p: Path(p).read_text().strip()
                                         for p in sorted(policies)}, indent=2)+'\n')
    saved = json.loads(args.state.read_text())
    for path, original in saved.items():
        value = 'performance' if args.mode == 'performance' else original
        subprocess.run(['sudo', '-n', 'tee', path], input=value+'\n',
                       text=True, stdout=subprocess.DEVNULL, check=True)
        assert Path(path).read_text().strip() == value
    print(args.mode, len(saved), 'policies')


if __name__ == '__main__':
    main()
