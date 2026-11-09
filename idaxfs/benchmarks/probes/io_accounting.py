#!/usr/bin/env python3
"""Separate cgroup block IO from process dirty-folio accounting in sync writes."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'benchmarks/support'))
sys.path.insert(0, str(ROOT/'benchmarks/experiments'))
from memory import isolated_reclaim_group
from supplement import preserve_and_clean


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    rows = []
    env = dict(os.environ, IDAX_ISOLATED_IO_ACCOUNTING='1', IDAX_BLOCK_TRANSPORT='ublk', IDAX_HOST_WRITEBACK='shared')
    for system in ('idax', 'overlaybd'):
        destination = args.output/system
        command = [sys.executable, str(ROOT/'benchmarks/experiments/write_case.py'),
            '--system', system, '--suite', 'sync', '--output', str(destination)]
        with isolated_reclaim_group(), (args.output/f'{system}.log').open('w') as log:
            subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        paths = [p for p in destination.glob('*.json') if 'systems' in json.loads(p.read_text())]
        assert len(paths) == 1
        sample = json.loads(paths[0].read_text())
        assert sample['result'] == 'PASS'
        start = None
        for row in sample['systems'][0]['access']:
            if row['test'] != 'host_observation':
                continue
            if row['phase'] == 'begin':
                start = row
                continue
            assert start and row['io_cgroup'] == start['io_cgroup']
            devices = {dev: {k: v-start['cgroup_io'].get(dev, {}).get(k, 0) for k,v in counts.items()}
                for dev, counts in row['cgroup_io'].items()}
            process = {role: {k: v-start['processes'].get(role, {}).get(k, 0) for k,v in counts.items()
                if k in ('write_bytes','read_bytes','wchar','rchar','cpu_ms')}
                for role, counts in row['processes'].items()}
            rows.append(dict(system=system, threads=row['threads'], devices=devices, processes=process))
        preserve_and_clean(sample, args.output)
    summary = dict(result='PASS', isolated_diagnostic=True, samples=rows,
        devices=subprocess.check_output(['lsblk','-J','-o','NAME,MAJ:MIN,TYPE'],text=True))
    (args.output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    print('PASS isolated IO accounting')


if __name__ == '__main__': main()
