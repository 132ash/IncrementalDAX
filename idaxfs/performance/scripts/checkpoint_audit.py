#!/usr/bin/env python3
"""Audit unpruned matrix output against captured sources; retained Git data stores prior audit results."""
import argparse
import json
from pathlib import Path
import re


def same_bytes(left, right):
    with left.open('rb') as a, right.open('rb') as b:
        while True:
            first, second = a.read(1 << 20), b.read(1 << 20)
            if first != second:
                return False
            if not first:
                return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots', nargs='+', type=Path)
    parser.add_argument('--source-root', type=Path,
                        default=Path(__file__).resolve().parents[2])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    rows, incomplete = [], []
    for root in args.roots:
        if (root / 'matrix.json').exists():
            matrix = json.loads((root / 'matrix.json').read_text())
        else:
            jobs = []
            pattern = re.compile(r'(trajectory-(?:a|b|large)|startup-read|write-regression)-(\d+)-(c0|c1|overlaybd)')
            for path in sorted(root.rglob('*.json')):
                match = pattern.fullmatch(path.stem)
                if match is None:
                    continue
                stage, pair, variant = match.groups()
                exit_record = root / (stage + '-exit.json')
                if exit_record.exists():
                    assert json.loads(exit_record.read_text())['returncode'] == 0
                else:
                    interrupted = json.loads((root / 'interruption.json').read_text())
                    assert path.name in interrupted['completed_samples']
                    assert interrupted['runtime_removed']
                jobs.append(dict(stage=stage, pair=int(pair), variant=variant,
                                 relative_output='.', returncode=0))
            matrix = dict(jobs=jobs)
        accepted = set()
        for job in matrix['jobs']:
            if job.get('returncode') != 0:
                incomplete.append(dict(root=str(root), stage=job['stage'],
                                       pair=job['pair'], variant=job['variant'],
                                       output=job['relative_output']))
                continue
            identity = (job['stage'], job['pair'], job['variant'])
            assert identity not in accepted, (root, identity)
            accepted.add(identity)
            directory = root / job['relative_output']
            lab = json.loads((directory / 'lab.json').read_text())
            assert lab['vcpu_host_cpus'] == list(range(0, 48, 2)), directory
            assert lab['ram_mib'] == 24576 and lab['reporting_order'] == 9, directory
            assert sorted(lab['package_systems']) == ['c0', 'c1', 'overlaybd'], directory
            assert json.loads((directory / 'lab-cleanup.json').read_text())['runtime_removed']
            label = f"{job['stage']}-{job['pair']}-{job['variant']}"
            stage = directory / job['stage']
            record = json.loads((stage / (label + '.json')).read_text())
            inventory_path = stage / (label + '-implementation') / 'inventory.json'
            if not inventory_path.is_file():
                parser.error(f'{inventory_path}: source copies are absent; use unpruned results/ output. '
                             'Retained performance/data/ keeps the completed final-fixed-audit.json.')
            inventory = json.loads(inventory_path.read_text())
            assert inventory['controller_cpus'] == list(range(24)), inventory_path
            compared = []
            for item in inventory['files']:
                source = args.source_root / Path(item['path']).relative_to('/mnt/lab/project')
                captured = inventory_path.parent / Path(item['copy']).name
                assert item['byte_equal'] and same_bytes(source, captured), (source, captured)
                compared.append(dict(source=str(source), captured=str(captured), byte_equal=True))
            for item in inventory['binaries']:
                binary = args.source_root / Path(item['path']).relative_to('/mnt/lab/project')
                stat = binary.stat()
                assert (stat.st_size, stat.st_mtime_ns) == (item['bytes'], item['mtime_ns']), (binary, item)
            config = record['configuration']
            assert config['prepare_mode'] == 'off', (directory, config)
            assert record['cold_body']['resident_bytes'] == 0, directory
            assert record['data_fds'] and all(row['direct'] for row in record['data_fds']), directory
            if record.get('cold_manifest'):
                assert record['cold_manifest']['resident_bytes'] == 0, directory
            if 'trajectory' in record:
                trajectory = record['trajectory']
                assert trajectory['preparation'] is None, directory
                fanout = trajectory['fanout']
                writeback = fanout['memory_save'].get('transfer', {}).get('writeback')
                if writeback:
                    assert not writeback['thread_alive'], directory
                    assert writeback['submitted_bytes'] == writeback['calls'] * writeback['chunk_bytes'], directory
                    assert writeback['submitted_bytes'] <= fanout['snapshot_bytes'], directory
                if job['variant'] != 'overlaybd':
                    checkpoints = [r['checkpoint'] for r in trajectory['tools'] if 'checkpoint' in r]
                    checkpoints.append(fanout['checkpoint'])
                    assert all(c['native']['inode_preserved'] and c['native']['payload_copy_bytes'] == 0
                               for c in checkpoints), directory
            if job['variant'] != 'overlaybd':
                assert config['min_native_bytes'] == 524288, directory
                assert config['source_policy'] == 'adaptive', directory
                assert config['descriptors'] == 'trained', directory
            preparation = json.loads((stage / 'input-preparation.json').read_text())
            rows.append(dict(root=str(root), stage=job['stage'], pair=job['pair'],
                             variant=job['variant'], path=str(stage / (label + '.json')),
                             source_files=compared, binaries=inventory['binaries'],
                             input_preparation=preparation, configuration=config,
                             lab_removed=True, cold_body=True))
    result = dict(samples=len(rows), source_comparisons=sum(len(r['source_files']) for r in rows),
                  completed=rows, incomplete_attempts=incomplete)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(result['samples'], 'samples;', result['source_comparisons'],
          'direct source comparisons;', len(incomplete), 'incomplete attempts retained')


if __name__ == '__main__':
    main()
