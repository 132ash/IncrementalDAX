#!/usr/bin/env python3
"""Summarize protocol stages and memory components, one VM group per sample."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics

from runtime import save
from report import validate


def stats(values):
    return dict(n=len(values), median=statistics.median(values), minimum=min(values), maximum=max(values))


def file_kind(path):
    p = Path(path)
    if '/dev/shm/' in path:
        return 'pools'
    if p.name == 'table.json' or (p.name.startswith('base-') and p.suffix == '.json'):
        return 'full_descriptions'
    if '/stores/' in path or p.name == 'nodes.data':
        return 'index_stores'
    if '/normalized/' in path or '/packed/' in path:
        return 'base_layers'
    if p.suffix in ('.data', '.index'):
        return 'upper_and_sealed_layers'
    return 'other_metadata'


def measurements(row):
    metrics = {}
    mean = statistics.mean
    if row['mode'] == 'timing':
        metrics['startup.group_setup_ms'] = row['group_start_ms'] - sum(w['instance_start_ms'] for w in row['startup'])
        metrics['startup.setup_per_worker_ms'] = metrics['startup.group_setup_ms'] / row['vms']
        for metric in ('instance_start_ms', 'initial_checkpoint_prepare_ms', 'pool_create_bind_ms'):
            metrics['startup.' + metric] = mean(w[metric] for w in row['startup'])
        for metric in row['startup'][0]['stages']:
            metrics['startup.' + metric] = mean(w['stages'][metric] for w in row['startup'])
        for turn in row['turns']:
            prefix = f'checkpoint-{turn["turn"]}.'
            workers = turn['checkpoint']
            for metric in workers[0]['stages']:
                metrics[prefix + metric] = mean(w['stages'][metric] for w in workers)
            for metric in ('prepare_ms', 'pause_ms', 'request_to_durable_ms', 'revisit_ms', 'dirty_pages'):
                metrics[prefix + metric] = mean(w[metric] for w in workers)
            if row['system'] == 'idax':
                for metric in ('copied_bytes', 'reused_bytes'):
                    metrics[prefix + metric] = mean(w['durable'][metric] for w in workers)
                for metric, first, last in (
                    ('save_worker_ms', 'started_ns', 'durable_ns'),
                    ('save_data_ms', 'started_ns', 'data_ns'),
                    ('save_metadata_ms', 'data_ns', 'durable_ns'),
                    ('save_queue_ms', 'requested_ns', 'started_ns'),
                ):
                    metrics[prefix + metric] = mean((w['durable'][last] - w['durable'][first]) / 1e6 for w in workers)
    else:
        guest_states = {'ready': [w['guest'] for w in row['startup']], 'shared': row['browse']}
        for turn in row['turns']:
            guest_states[f'turn-{turn["turn"]}-dirty'] = turn['workload']
            guest_states[f'turn-{turn["turn"]}-durable'] = turn['content']
        for state in row['memory']:
            prefix = state['stage'] + '.'
            observed = guest_states[state['stage']]
            if all('guest_memory' in w for w in observed):
                if all('agent_peak_rss_bytes' in w['guest_memory'] for w in observed):
                    metrics[prefix + 'guest.agent_peak_rss_bytes'] = sum(w['guest_memory']['agent_peak_rss_bytes'] for w in observed)
                for source, fields in (('agent_process', ('Pss', 'Pss_Anon', 'Pss_File')),
                                       ('meminfo', ('AnonPages', 'Cached', 'Slab', 'SUnreclaim', 'PageTables'))):
                    for field in fields:
                        metrics[prefix + 'guest.' + source + '.' + field + '_bytes'] = sum(
                            w['guest_memory'][source].get(field, 0) for w in observed)
            for metric in ('process_pss_bytes', 'observed_physical_union_bytes', 'backing_resident_bytes',
                           'backing_outside_processes_bytes', 'qemu_shared_backing_bytes',
                           'qemu_backing_duplicate_bytes', 'controller_pss_bytes'):
                metrics[prefix + metric] = state[metric]
            for role in ('qemu', 'backend'):
                for field in ('Pss', 'Pss_Anon', 'Pss_File', 'Pss_Shmem'):
                    metrics[prefix + role + '.' + field + '_bytes'] = sum(
                        p.get(field, 0) for p in state['processes'] if p['role'] == role)
            categories = defaultdict(int)
            for item in state['files']:
                categories[file_kind(item['path'])] += item['resident_bytes']
            for kind, value in categories.items():
                metrics[prefix + 'file_resident.' + kind + '_bytes'] = value
            for role in ('qemu', 'backend'):
                metrics[prefix + role + '.processes'] = sum(p['role'] == role for p in state['processes'])
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    summary = json.loads((args.directory / 'summary.json').read_text())
    validate(json.loads((args.directory / 'plan.json').read_text()), summary)
    groups = defaultdict(list)
    for row in summary['samples']:
        for metric, value in measurements(row).items():
            groups[(row['app'], row['vms'], row['mode'], row['system'], metric)].append(value)
    save(args.directory / 'breakdown.json', dict(status='PASS',
        sampling='one group per repeat; timing worker stages averaged within each group; memory summed/deduplicated',
        metrics=[dict(app=a, vms=v, mode=m, system=s, metric=k, **stats(values))
                 for (a, v, m, s, k), values in sorted(groups.items())]))


if __name__ == '__main__':
    main()
