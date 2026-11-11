#!/usr/bin/env python3
"""Report paired group-level timing and memory observations without mixing runs."""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import statistics

from cleanup import save


def key(row):
    return tuple(row[name] for name in ('app', 'vms', 'mode', 'repeat', 'system'))


def validate(plan, summary):
    if summary['status'] != 'PASS':
        raise ValueError('the run has not completed successfully')
    expected = {key(row) for row in plan['schedule']}
    actual = [key(row) for row in summary['samples']]
    if len(set(actual)) != len(actual) or set(actual) != expected:
        raise ValueError('missing, duplicate or unexpected comparison samples')
    for row in summary['samples']:
        if row['result'] != 'PASS' or len(row['turns']) != 2 or len(row['snapshots']) != row['vms']:
            raise ValueError('incomplete worker/checkpoint validation')
        if any(len(states) != 2 or any(state['result'] != 'PASS' for state in states) for states in row['snapshots']):
            raise ValueError('independent snapshot verification failed')
        for turn in row['turns']:
            if len(turn['workload']) != row['vms'] or len(turn['checkpoint']) != row['vms']:
                raise ValueError('missing worker observation')
        if row['mode'] == 'memory':
            stages = ['ready', 'shared', 'turn-1-dirty', 'turn-1-durable', 'turn-2-dirty', 'turn-2-durable']
            if [m['stage'] for m in row['memory']] != stages:
                raise ValueError('memory stages do not match the workload')


def observations(row):
    result = {}
    if row['mode'] == 'timing':
        result.update(group_start_ms=row['group_start_ms'], active_group_ms=row['active_group_ms'],
            start_plus_active_ms=row['group_start_ms'] + row['active_group_ms'])
        if row.get('startup'):
            result['startup.group_setup_ms'] = row['group_start_ms'] - sum(s['instance_start_ms'] for s in row['startup'])
            for metric in ('instance_start_ms', 'initial_checkpoint_prepare_ms', 'pool_create_bind_ms'):
                result['startup.' + metric] = statistics.mean(s[metric] for s in row['startup'])
            for metric in ('backend_ms', 'vm_construct_ms', 'base_publish_ms', 'guest_boot_mount_ms'):
                result['startup.' + metric] = statistics.mean(s.get('stages', {}).get(metric, 0) for s in row['startup'])
        total = [worker['command_ms'] for worker in row['browse']]
        result['browse.command_ms'] = statistics.mean(total)
        for worker in range(row['vms']):
            total[worker] += sum(turn['workload'][worker]['command_ms'] for turn in row['turns'])
        result['all_commands_per_worker_ms'] = statistics.mean(total)
        result['all_commands_slowest_worker_ms'] = max(total)
        result['commands_after_initial_status_ms'] = statistics.mean(
            total[i] - row['browse'][i]['steps'][0]['milliseconds'] for i in range(row['vms']))
        for phase, workloads in [('browse', row['browse'])] + [
                (f'turn-{turn["turn"]}', turn['workload']) for turn in row['turns']]:
            for number, step in enumerate(workloads[0]['steps']):
                result[f'{phase}.{step["name"]}_ms'] = statistics.mean(w['steps'][number]['milliseconds'] for w in workloads)
                for metric in ('cpu_ms', 'minor_faults', 'major_faults'):
                    if metric in step:
                        result[f'{phase}.{step["name"]}.{metric}'] = statistics.mean(w['steps'][number][metric] for w in workloads)
            for category in ('read', 'write', 'metadata'):
                result[f'{phase}.{category}_ms'] = statistics.mean(sum(
                    s['milliseconds'] for s in w['steps'] if s['category'] == category) for w in workloads)
            result[f'{phase}.cpu_ms'] = statistics.mean(sum(s['cpu_ms'] for s in w['steps']) for w in workloads)
        for turn in row['turns']:
            prefix = f'turn-{turn["turn"]}'
            result[prefix + '.group_ms'] = turn['group_ms']
            result[prefix + '.next_prepare_ms'] = statistics.mean(turn['next_prepare_ms'])
            for metric in ('pause_ms', 'request_to_durable_ms', 'revisit_ms'):
                values = [c[metric] for c in turn['checkpoint']]
                result[prefix + '.' + metric] = statistics.mean(values)
                result[prefix + '.max_' + metric] = max(values)
            for metric in ('prepare_ms', 'next_pool_ms', 'request_to_completed_ms'):
                if metric in turn['checkpoint'][0]:
                    result[prefix + '.' + metric] = statistics.mean(c[metric] for c in turn['checkpoint'])
            # Keep asymmetric protocol stages in the raw samples; common stages are paired.
            for metric in ('prepare_roundtrip_ms', 'install_resume_ms'):
                if metric in turn['checkpoint'][0].get('stages', {}):
                    result[prefix + '.' + metric] = statistics.mean(c['stages'][metric] for c in turn['checkpoint'])
    else:
        metrics = ('qemu_pss_bytes', 'backend_pss_bytes', 'process_pss_bytes',
            'observed_physical_union_bytes', 'backing_outside_processes_bytes',
            'qemu_shared_backing_bytes', 'qemu_backing_duplicate_bytes')
        ready = row['memory'][0]
        for state in row['memory']:
            for metric in metrics:
                result[state['stage'] + '.' + metric] = state[metric]
            if state.get('controller_pss_bytes') is not None:
                result[state['stage'] + '.controller_pss_bytes'] = state['controller_pss_bytes']
            for metric in ('process_pss_bytes', 'observed_physical_union_bytes'):
                result[state['stage'] + '.growth_' + metric] = state[metric] - ready[metric]
    return result


def aggregate(rows):
    groups = defaultdict(dict)
    flat = []
    for row in rows:
        for metric, value in observations(row).items():
            groups[(row['app'], row['vms'], row['mode'], metric)].setdefault(row['system'], {})[row['repeat']] = value
            flat.append(dict(app=row['app'], vms=row['vms'], mode=row['mode'], repeat=row['repeat'],
                system=row['system'], metric=metric, value=value))
    comparisons = []
    for (app, vms, mode, metric), systems in sorted(groups.items()):
        if set(systems) != {'idax', 'overlaybd'} or systems['idax'].keys() != systems['overlaybd'].keys():
            raise ValueError('unpaired observations')
        def stats(values):
            values = list(values)
            return dict(n=len(values), median=statistics.median(values), minimum=min(values), maximum=max(values))
        compared = dict(app=app, vms=vms, mode=mode, metric=metric,
            idax=stats(systems['idax'].values()), overlaybd=stats(systems['overlaybd'].values()))
        differences = [systems['idax'][repeat] - systems['overlaybd'][repeat] for repeat in systems['idax']]
        compared['paired_difference'] = stats(differences)
        compared['paired_percent'] = stats([100 * (systems['idax'][r] / systems['overlaybd'][r] - 1)
            for r in systems['idax']]) if all(systems['overlaybd'].values()) else None
        comparisons.append(compared)
    return comparisons, flat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    plan = json.loads((args.directory / 'plan.json').read_text())
    summary = json.loads((args.directory / 'summary.json').read_text())
    validate(plan, summary)
    after = json.loads((args.directory / 'environment-after.json').read_text())
    if not after['restored'] or after['errors']:
        raise ValueError('environment was not restored')
    if not json.loads((args.directory / 'runtime-cleanup.json').read_text())['removed']:
        raise ValueError('fixture runtime directory remains')
    for row in summary['samples']:
        directory = args.directory / 'samples' / '{app}-{vms}vm-{mode}-{repeat}-{system}'.format(**row)
        clean = json.loads((directory / 'cleanup.json').read_text())['workers']
        if len(clean) != row['vms'] or any(v['result'] != 'PASS' for v in clean):
            raise ValueError('worker cleanup incomplete')
        if not json.loads((directory / 'records.json').read_text())['runtime_removed']:
            raise ValueError('runtime directory remains')
    comparisons, flat = aggregate(summary['samples'])
    save(args.directory / 'analysis.json', dict(status='PASS', groups=len(summary['samples']), comparisons=comparisons))
    with (args.directory / 'samples.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=['app', 'vms', 'mode', 'repeat', 'system', 'metric', 'value'])
        writer.writeheader()
        writer.writerows(flat)
    lines = ['# Agent 文件操作对比', '', '每个采样单位是一组同时运行的实例。先在组内汇总，再跨轮次取中位数。括号为最小～最大值。', '',
        '| 任务 | VM | 指标 | IDAX | OverlayBD | 配对差中位数 |', '| --- | ---: | --- | ---: | ---: | ---: |']
    selected = {'all_commands_per_worker_ms', 'active_group_ms', 'start_plus_active_ms'}
    selected.update(f'turn-{turn}.{metric}' for turn in (1, 2) for metric in ('pause_ms', 'request_to_durable_ms', 'revisit_ms'))
    selected.update(f'{phase}.{metric}' for phase in ('ready', 'shared', 'turn-2-durable')
        for metric in ('process_pss_bytes', 'observed_physical_union_bytes', 'qemu_shared_backing_bytes'))
    for row in comparisons:
        if row['metric'] not in selected:
            continue
        scale = 1 << 20 if row['metric'].endswith('_bytes') else 1
        unit = 'MiB' if scale != 1 else 'ms'
        def fmt(values):
            return f'{values["median"] / scale:.2f} ({values["minimum"] / scale:.2f}～{values["maximum"] / scale:.2f})'
        lines.append(f'| {row["app"]} | {row["vms"]} | {row["metric"]} / {unit} | {fmt(row["idax"])} | {fmt(row["overlaybd"])} | {row["paired_difference"]["median"] / scale:+.2f} |')
    lines.extend(['', '逐命令、CPU、最慢实例、各阶段内存和逐轮配对百分比见 analysis.json；逐轮值见 samples.csv。', ''])
    (args.directory / 'RESULTS.md').write_text('\n'.join(lines))


if __name__ == '__main__':
    main()
