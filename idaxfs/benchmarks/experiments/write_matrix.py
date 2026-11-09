#!/usr/bin/env python3
"""Run current IDAX/OverlayBD samples serially, alternating system order."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--systems', default='idax,overlaybd')
    parser.add_argument('--variants', default='mapped,pool-huge,hot')
    parser.add_argument('--sizes', default='4096')
    parser.add_argument('--completion', choices=('durable', 'memory'), default='durable')
    parser.add_argument('--suite', choices=('checkpoint', 'sync'), default='checkpoint')
    parser.add_argument('--background', choices=('shared', 'per-upper', 'off'), default='shared')
    diagnostic = parser.add_mutually_exclusive_group()
    diagnostic.add_argument('--profile', action='store_true')
    diagnostic.add_argument('--mechanism', action='store_true')
    diagnostic.add_argument('--allocations', action='store_true')
    parser.add_argument('--dry-run', action='store_true', help='Print the exact command matrix without running VMs')
    args = parser.parse_args()
    systems, variants, sizes = args.systems.split(','), args.variants.split(','), args.sizes.split(',')
    if args.rounds < 1 or not set(systems) <= {'idax', 'overlaybd'}:
        parser.error('use positive rounds and systems idax,overlaybd')
    if not set(variants) <= {'mapped', 'pool-range', 'pool-huge', 'hot', 'unmapped', 'empty-ptes',
                            'pool-huge-unmapped', 'pool-huge-empty-ptes'}:
        parser.error('unknown write variant')
    if not set(sizes) <= {'4096', '65536', '262144'}:
        parser.error('sizes are 4096,65536,262144')
    if args.completion == 'memory' and 'overlaybd' in systems:
        parser.error('memory completion uses --systems idax')
    if args.suite == 'sync' and (variants != ['mapped'] or sizes != ['4096'] or
            args.profile or args.mechanism or args.allocations or args.completion != 'durable'):
        parser.error('sync uses --variants mapped --sizes 4096 and durable completion')
    output = args.output.resolve()
    planned = []
    for repeat in range(args.rounds):
        for variant in variants:
            for size in sizes:
                for system in systems if repeat % 2 == 0 else list(reversed(systems)):
                    if variant.startswith('pool-') and system != 'idax':
                        continue
                    name = f'{repeat}-{system}-{variant}-{size}'
                    command = [sys.executable, str(Path(__file__).with_name('write_case.py')),
                        '--system', system, '--variant', variant, '--write-bytes', size,
                        '--completion', args.completion, '--background', args.background,
                        '--suite', args.suite, '--output', str(output / name)]
                    for flag in ('profile', 'mechanism', 'allocations'):
                        if getattr(args, flag):
                            command.append('--' + flag)
                    planned.append(dict(name=name, command=command))
    if args.dry_run:
        print(json.dumps(planned, indent=2))
        return
    output.mkdir(parents=True, exist_ok=True)
    records = output / 'commands.json'
    rows = json.loads(records.read_text()) if records.exists() else []
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    for sample in planned:
        name, command = sample['name'], sample['command']
        previous = next((row for row in reversed(rows) if row['name'] == name), None)
        if previous and previous['exit_code'] == 0:
            assert previous['command'] == command and previous['source_revision'] == revision, name
            continue
        destination = output / name
        if destination.exists():
            failed = output / 'attempts' / f'{name}-{time.time_ns()}'
            failed.parent.mkdir(exist_ok=True)
            destination.rename(failed)
            if (output / f'{name}.log').exists():
                (output / f'{name}.log').rename(failed / 'command.log')
        print('START', name, flush=True)
        started = time.time_ns()
        with (output / f'{name}.log').open('w') as stream:
            result = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
        rows.append(sample | dict(start_ns=started, end_ns=time.time_ns(),
            exit_code=result.returncode, source_revision=revision))
        records.write_text(json.dumps(rows, indent=2) + '\n')
        result.check_returncode()
        data = [json.loads(p.read_text()) for p in destination.glob('*.json')]
        data = [s for s in data if 'systems' in s]
        assert len(data) == 1 and data[0]['result'] == 'PASS', name
        work = Path(data[0]['work']).resolve()
        assert work.parent == ROOT / 'runtime/runs'
        for path in work.rglob('*'):
            if path.is_file() and not path.is_symlink() and path.suffix in ('.json', '.jsonl', '.log') and path.stat().st_size <= 8 << 20:
                saved = output / 'runtime' / work.name / path.relative_to(work)
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, saved)
        subprocess.run(['sudo', '-n', 'rm', '-rf', '--', str(work)], check=True)
        print('PASS', name, flush=True)


if __name__ == '__main__':
    main()
