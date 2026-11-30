#!/usr/bin/env python3
"""Recompute the documented comparisons from archived, paired raw samples."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median

from memory_results import metrics
from startup_acceptance import summarize

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'performance/data'


def compare(rows, batch, candidate, baseline):
    result = []
    for stage in sorted({row['stage'] for row in rows}):
        pairs = {}
        for row in rows:
            if row['stage'] == stage:
                pair = pairs.setdefault(row['pair'], {})
                if row['variant'] in pair:
                    raise ValueError(f'duplicate sample: {stage}/{row["pair"]}/{row["variant"]}')
                pair[row['variant']] = row
        matched = [pair for pair in pairs.values() if candidate in pair and baseline in pair]
        if not matched:
            continue
        keys = set.union(*(set(pair[candidate]['values']) & set(pair[baseline]['values']) for pair in matched))
        for key in sorted(keys):
            available = [pair for pair in matched if key in pair[candidate]['values'] and key in pair[baseline]['values']]
            a = [pair[candidate]['values'][key] for pair in available]
            b = [pair[baseline]['values'][key] for pair in available]
            ratios = [x / y for x, y in zip(a, b) if y > 0]
            result.append(dict(batch=batch, stage=stage, candidate=candidate, baseline=baseline,
                metric=key, pairs=len(available), candidate_median=median(a), baseline_median=median(b),
                paired_ratio_median=median(ratios) if len(ratios) == len(available) else None,
                paired_delta_median=median(x-y for x, y in zip(a, b)),
                candidate_min=min(a), candidate_max=max(a), baseline_min=min(b), baseline_max=max(b),
                samples=[dict(pair=pair[candidate]['pair'], candidate=pair[candidate]['path'],
                    baseline=pair[baseline]['path'], candidate_value=x, baseline_value=y)
                    for pair, x, y in zip(available, a, b)]))
    return result


def build():
    startup = DATA / '20261129-startup-preparation/final'
    current = summarize([startup / name for name in ('app', 'branch', 'branch-additional', 'read-confirm')])
    for row in current['samples']:
        row['path'] = str(Path(row['path']).relative_to(ROOT))
    footprint = DATA / '20261129-memory-footprint/selected'
    selection = json.loads((footprint / 'final/summary.json').read_text())
    previous = []
    old = 'improvement/20261129-memory-footprint/results/'
    for row in selection['rows']:
        relative = row['file'].replace(old, 'performance/data/20261129-memory-footprint/', 1)
        record = json.loads((ROOT / relative).read_text())
        values = metrics(record)
        assert values == row['values'], relative
        for access in record.get('access', []):
            io = access.get('cold', {}).get('disk_io', {})
            if io:
                values[access['kind'] + '_disk_mib'] = sum(item['read_bytes'] for item in io.values()) / (1 << 20)
                values[access['kind'] + '_disk_requests'] = sum(item['read_requests'] for item in io.values())
        if row['stage'] == 'sparse':
            io = record['disk_io']
            values['sparse_disk_mib'] = sum(item['read_bytes'] for item in io.values()) / (1 << 20)
            values['sparse_disk_requests'] = sum(item['read_requests'] for item in io.values())
        if 'checkpoint' in record:
            cp = record['checkpoint']
            values['checkpoint_ms'] = (cp['pause_ns'] + cp.get('retirement', {}).get('elapsed_ns', 0)) / 1e6
        if 'branch' in record:
            for name in ('save_ns', 'restore_group_ns'):
                values[name.removesuffix('_ns') + '_s'] = record['branch'][name] / 1e9
        previous.append(dict(stage=row['stage'], pair=row['pair'], variant=row['variant'],
                             path=relative, values=values))
    rows = compare(current['samples'], 'startup-20261129', 's1', 'overlaybd')
    rows += compare(current['samples'], 'startup-20261129', 's1', 's0')
    rows += compare(previous, 'footprint-20261129', 'native', 'overlaybd')
    rows += compare(previous, 'footprint-20261129', 'native', 'n0')
    return dict(sample_counts=dict(startup=len(current['samples']), footprint=len(previous)),
        method='Median of within-batch paired ratios; absolute medians and per-pair sources retained.',
        comparisons=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=DATA / 'comparison-20261129.json')
    args = parser.parse_args()
    report = build()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    with args.output.with_suffix('.csv').open('w', newline='') as stream:
        fields = [key for key in report['comparisons'][0] if key != 'samples']
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(report['comparisons'])
    print(f'{report["sample_counts"]}; {len(report["comparisons"])} metric comparisons')


if __name__ == '__main__':
    main()
