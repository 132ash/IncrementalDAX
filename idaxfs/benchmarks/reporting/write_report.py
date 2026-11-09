#!/usr/bin/env python3
"""Summarize recorded samples with medians and observed ranges."""
import argparse
import json
from pathlib import Path
from statistics import median


def argument(command, flag, default=None):
    return command[command.index(flag)+1] if flag in command else default


def read_samples(directory):
    rows = []
    latest = {record['name']: record for record in json.loads((directory/'commands.json').read_text())}
    for record in latest.values():
        if record['exit_code']:
            continue
        command = record['command']
        if Path(command[1]).name != 'write_case.py':
            continue
        paths = [p for p in (directory/record['name']).glob('*.json')
                 if 'systems' in json.loads(p.read_text())]
        if len(paths) != 1:
            raise ValueError((record['name'], paths))
        sample = json.loads(paths[0].read_text())
        assert sample['result'] == 'PASS'
        system = sample['systems'][0]
        build = argument(command, '--build', 'current')
        row = dict(name=record['name'], source=str(paths[0]),
                   build=build, system=argument(command, '--system'),
                   variant=argument(command, '--variant', 'mapped'),
                   size=int(argument(command, '--write-bytes', 4096)),
                   completion=argument(command, '--completion', 'durable'),
                   background=('per-upper' if build in ('p18', 'pre-d')
                               else argument(command, '--background', 'shared')),
                   suite=argument(command, '--suite', 'checkpoint'),
                   diagnostic=('latencies' if '--latencies' in command else
                               'allocations' if '--allocations' in command else
                               'profile' if '--profile' in command else
                               'mechanism' if '--mechanism' in command else 'none'),
                   result=sample['result'])
        values = row['values'] = {}
        run = system['rounds'][0]
        for field in ('write_ms', 'fsync_ms', 'pause_wall_ms', 'request_to_memory_ack_ms',
                      'write_end_to_durable_ack_ms', 'request_to_durable_ack_ms',
                      'checkpoint_write_bytes', 'background_tail_ms', 'refault_ms', 'warm_touch_ms',
                      'first_cow_ms', 'guest_minor_faults', 'guest_major_faults', 'detach_ms', 'install_ms'):
            if isinstance(run.get(field), (int, float)):
                values[field] = run[field]
        if isinstance(run.get('prepare_ms'), (int, float)):
            values['checkpoint_prepare_ms'] = run['prepare_ms']
        for field, value in run.get('host_ms', {}).items():
            if isinstance(value, (int, float)):
                values['checkpoint_host_'+field+'_ms'] = value
        before = run.get('writeback_before', {})
        if 'dirty_pages' in before:
            values['checkpoint_dirty_bytes'] = before['dirty_pages'] * 4096
            values['background_before_checkpoint_bytes'] = (
                before['source']['background']['completed_pages'] * 4096)
        diagnostic = run.get('write_diagnostic')
        if diagnostic:
            preparation = diagnostic.get('pool_prefault') or {}
            values.update(write_ms=diagnostic['elapsed_ms'],
                          prewrite_ms=diagnostic.get('prewrite_ms', 0),
                          guest_write_cpu_ms=diagnostic['thread_cpu_ms'],
                          preparation_ms=preparation.get('elapsed_ms', 0),
                          guest_preparation_cpu_ms=preparation.get('thread_cpu_ms', 0))
            if 'metadata_after_bytes' in preparation:
                values['preparation_metadata_bytes'] = (preparation['metadata_after_bytes']-
                                                       preparation['metadata_before_bytes'])
            if preparation.get('host'):
                batches = preparation['host']['batches']
                values['prepared_huge_bytes'] = sum(b.get('huge-bytes', b.get('huge_bytes', 0))
                                                     for b in batches)
                values['preparation_huge_errors'] = sum(b.get('huge-errors', b.get('huge_errors', 0))
                                                        for b in batches)
            values['preparation_write_ms'] = values['write_ms']+values['preparation_ms']
            values['preparation_to_durable_ms'] = (values['preparation_write_ms']+
                                                    run['write_end_to_durable_ack_ms'])
            if run.get('write_end_to_resume_ms') is not None:
                values['preparation_to_resume_ms'] = values['preparation_write_ms']+run['write_end_to_resume_ms']
            for label, delta in (('write', diagnostic.get('host_delta', {})),
                                 ('preparation', preparation.get('host_delta', {}))):
                values[label+'_kvm_faults'] = delta.get('kvm', {}).get('pf_taken', 0)
                values[label+'_resident_bytes'] = delta.get('pool', {}).get('resident_bytes', 0)
                for role in ('qemu', 'backend'):
                    stats = delta.get(role, {})
                    values[f'{label}_{role}_cpu_ms'] = stats.get('user_ms', 0)+stats.get('system_ms', 0)
                    for field in ('voluntary_ctxt_switches', 'nonvoluntary_ctxt_switches'):
                        if field in stats:
                            values[f'{label}_{role}_{field}'] = stats[field]
            values.update({'transition_'+key: value for key, value in diagnostic.get('transition_delta', {}).items()})
            values['guest_write_sectors'] = diagnostic.get('block_delta', [0]*7)[6]
        resources = system.get('resources', {})
        total_cpu = 0
        for role, stats in resources.get('delta', {}).items():
            total_cpu += stats.get('cpu_ms', 0)
            for field in ('cpu_ms', 'write_bytes', 'cancelled_write_bytes'):
                if field in stats:
                    values[f'whole_{role}_{field}'] = stats[field]
        values['whole_process_cpu_ms'] = total_cpu
        for role, stats in resources.get('sampled_peak', {}).items():
            for field in ('threads', 'rss_bytes'):
                if field in stats:
                    values[f'peak_{role}_{field}'] = stats[field]
        for access in system.get('access', []):
            if access.get('test') == 'concurrent_fsync':
                for field in ('mib_s', 'fsync_p50_us', 'fsync_p95_us', 'fsync_p99_us'):
                    if field in access:
                        values[f"sync_{access['threads']}t_{field}"] = access[field]
        rows.append(row)
    return rows


def summarize(rows):
    groups = {}
    for row in rows:
        key = '/'.join(str(row[k]) for k in ('build', 'system', 'variant', 'size', 'completion', 'background', 'suite', 'diagnostic'))
        groups.setdefault(key, []).append(row)
    output = {}
    for key, members in groups.items():
        fields = set().union(*(row['values'] for row in members))
        values = {}
        for field in sorted(fields):
            observations = [r['values'][field] for r in members if field in r['values']]
            values[field] = dict(median=median(observations), minimum=min(observations),
                                 maximum=max(observations), count=len(observations))
        output[key] = dict(samples=[r['name'] for r in members], values=values)
    return dict(samples=rows, groups=output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories', nargs='+', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--build', help='Select a recorded build label')
    parser.add_argument('--source-revision', help='Source revision of the measured implementation')
    args = parser.parse_args()
    rows = [row for directory in args.directories for row in read_samples(directory)]
    if args.build:
        rows = [row for row in rows if row['build'] == args.build]
    if not rows:
        parser.error('no matching samples')
    result = summarize(rows)
    if args.source_revision:
        result['source_revision'] = args.source_revision
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
