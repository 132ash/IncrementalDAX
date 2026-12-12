"""Check and summarize the three warm replays of one fixed Xarray group."""
import csv
from pathlib import Path
from statistics import median

A, B, R = 'agentenv-upstream', 'overlaybd-preserve', 'overlaybd-resident'
COLUMNS = ('elapsed_s', 'tools_sum_s', 'cpu_s', 'peak_mib', 'memory_gib_seconds', 'read_mib', 'reads')
IDENTITY = ('backend', 'host_id', 'build_id', 'config_id', 'campaign_identity', 'events_sha256',
            'think_time', 'wait_requested_sum_s', 'body_direct_io', 'resident_reads', 'durable_flush',
            'vmm_cache', 'guest_kernel', 'boot_root_ra_kib', 'boot_tools_ra_kib', 'boot_pcp_fraction')


def check(row, expected):
    for key, value in expected.items():
        if row.get(key) != value:
            raise ValueError(f"{row['series']} {row['backend']} {key} differs")


def read_runs(path):
    with path.open(newline='', encoding='utf-8') as source:
        rows = list(csv.DictReader(source))
    verified = [r for r in rows if r['admission'] == 'verification']
    runs = {key: {} for key in (A, B, R)}
    for row in rows:
        if not row['fixed_group_repeat']:
            continue
        backend = row['backend']
        repeat = int(row['fixed_group_repeat'])
        if repeat in runs[backend]:
            raise ValueError('duplicate timing')
        check(row, dict(admission='diagnostic_only' if backend == R else 'accepted', verified='0'))
        match, = [v for v in verified if v['run_id'] == row['verification_run_id']]
        check(match, dict(verified='2', successes='0', series=row['verification_series']))
        check(match, {key: row[key] for key in IDENTITY})
        for item in (match, row):
            check(item, dict(identity_ok='True', status='PASS', cleanup='True', replay='True',
                             think_time='recorded', completed='2', expected='2'))
            if backend in (B, R):
                check(item, dict(body_direct_io='True', durable_flush='True', vmm_cache='Writeback',
                                 boot_root_ra_kib='128', boot_tools_ra_kib='128', boot_pcp_fraction='128',
                                 resident_reads='True' if backend == R else ''))
            if backend == R and int(item['resident_mappings']) <= 0:
                raise ValueError('missing resident mapping')
        runs[backend][repeat] = row
    if any(set(group) != {1, 2, 3} for group in runs.values()):
        raise ValueError('missing fixed-group repeat')
    timed = [row for group in runs.values() for row in group.values()]
    if len({row['run_id'] for row in timed + verified}) != len(timed + verified):
        raise ValueError('repeated run identifier')
    for key in ('host_id', 'campaign_identity', 'events_sha256', 'wait_requested_sum_s'):
        if len({row[key] for row in timed if row[key]}) != 1 or not all(row[key] for row in timed):
            raise ValueError('inconsistent group ' + key)
    if len({r['build_id'] for name in (B, R) for r in runs[name].values()}) != 1:
        raise ValueError('inconsistent integrated build')
    return runs


def main():
    runs = read_runs(Path(__file__).with_suffix('.csv'))
    print('| 模式 | 三次回放秒 | 中位秒 | 工具秒 | CPU 核秒 | 峰值 MiB | GiB·s | 读 MiB | 读次数 |')
    print('| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |')
    for name, label in ((A, 'A'), (B, 'B'), (R, 'B 驻留读')):
        rows = [runs[name][i] for i in (1, 2, 3)]
        times = ' / '.join(f"{float(r['elapsed_s']):.3f}" for r in rows)
        values = [median(float(r[k]) for r in rows) for k in COLUMNS]
        print(f'| {label} | {times} | {values[0]:.3f} | ' +
              ' | '.join(f'{n:.2f}' for n in values[1:-1]) + f' | {values[-1]:.0f} |')
    for source, target in ((A, B), (A, R), (B, R)):
        print(source, '→', target)
        for key in COLUMNS:
            pairs = [(float(runs[source][i][key]), float(runs[target][i][key])) for i in (1, 2, 3)]
            delta = median(y - x for x, y in pairs)
            ratios = [100 * (y / x - 1) for x, y in pairs if x]
            change = f'{median(ratios):+.2f}%' if len(ratios) == len(pairs) else 'n/a'
            print(f'  {key:20s} {delta:+.3f}  {change}')


if __name__ == '__main__':
    main()
