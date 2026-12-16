"""Verify a public batch and decompose the difference in memory integrals by graph."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from math import isfinite
from pathlib import Path
from statistics import mean


def load(folder):
    checked = set()
    for line in (folder / 'SHA256SUMS').read_text().splitlines():
        digest, name = line.split('  ', 1)
        if (Path(name).name != name or name in checked
                or hashlib.sha256((folder / name).read_bytes()).hexdigest() != digest):
            raise ValueError('changed or duplicate export ' + name)
        checked.add(name)

    def rows(name):
        if name not in checked:
            raise ValueError('missing checksum for ' + name)
        with (folder / name).open(newline='') as src:
            return list(csv.DictReader(src))

    graphs, pairs, metrics, cuts = map(rows, ('graphs.csv', 'pairs.csv', 'metrics.csv', 'cuts.csv'))
    by_name = {p['scenario']: p for p in pairs}
    keys = ('task_id', 'strategy', 'events_sha256')
    if (not graphs or len(graphs) != len(pairs) or len(pairs) != len(by_name)
            or {g['scenario'] for g in graphs} != by_name.keys()
            or any(r['scenario'] not in by_name or any(r[k] != by_name[r['scenario']][k] for k in keys)
                   for r in graphs + metrics)):
        raise ValueError('unpaired graphs')
    expected = Counter((name, v) for name in by_name for v in 'ASC')
    if (Counter((r['scenario'], r['variant']) for r in metrics) != expected
            or len({r['host_id'] for r in metrics}) != 1 or not metrics[0]['host_id']
            or len({r['run_id'] for r in metrics}) != len(metrics)):
        raise ValueError('incomplete triplets or different host')
    for r in metrics:
        if r['status'] != 'PASS' or r['cleanup_verified'] != 'True' or float(r['model_wait_s']) != 0:
            raise ValueError('invalid run')
        for key in ('peak_gib', 'gib_s', 'elapsed_s'):
            value = float(r[key])
            if not isfinite(value) or value <= 0 or value != float(by_name[r['scenario']][r['variant']+'_'+key]):
                raise ValueError('invalid paired cost')
    def identity(r):
        return r['run_id'], r['scenario'], r['variant'], r['events_sha256']

    if (len({(c['run_id'], c['snapshot_id']) for c in cuts}) != len(cuts)
            or Counter(map(identity, cuts)) != Counter({identity(r): int(r['snapshots']) for r in metrics})):
        raise ValueError('wrong cut counts')
    return pairs, metrics, cuts


def summaries(metrics, cuts):
    for v in 'ASC':
        group = [r for r in metrics if r['variant'] == v]
        events = [r for r in cuts if r['variant'] == v]

        def total(key, scale=1):
            return sum(float(r[key]) for r in group) / scale

        def saved(key):
            return sum(int(c[key] or 0) for c in events)

        yield dict(variant=v, graphs=len(group), mean_peak_gib=mean(float(r['peak_gib']) for r in group),
                   gib_s=total('gib_s'), elapsed_s=total('elapsed_s'), io_gib=total('io_bytes', 2**30),
                   saves=len(events), create_s=total('create_sum_s'), handoff_s=saved('handoff_ns')/1e9,
                   parent_exit_s=saved('parent_exit_ns')/1e9, restore_ready_s=total('executable_ready_sum_s'),
                   restores=int(total('physical_restores')), tools=int(total('tools')),
                   feedback_diffs=int(total('feedback_diffs')), shared_diffs=int(total('shared_feedback_diffs')),
                   passed=int(total('passed')), verified=int(total('verified')),
                   ram_payload_gib=saved('payload_bytes')/2**30, zero_payload_pages=saved('zero_payload_pages'),
                   zero_record_pages=saved('zero_record_pages'), incremental_pages=saved('incremental_installed_pages'))


def decompose(pair):
    """Exact symmetric split of S minus C, with each graph paired before summing."""
    ts, tc = (float(pair[v + '_elapsed_s']) for v in 'SC')
    ms, mc = float(pair['S_gib_s']) / ts, float(pair['C_gib_s']) / tc
    return ms, mc, (ts - tc) * (ms + mc) / 2, (ms - mc) * (ts + tc) / 2


def diagnose(pairs, metrics, cuts):
    print('graph   S_GiB C_GiB  time_GiB_s mean_GiB_s net_GiB_s  first_tool_read_MiB(S,C)')
    time_sum = mean_sum = 0.
    for pair in pairs:
        ms, mc, time_term, mean_term = decompose(pair)
        time_sum += time_term
        mean_sum += mean_term
        name = pair['scenario']
        reads = {r['variant']: int(r['first_fork_read_bytes']) / 2**20 for r in metrics if r['scenario'] == name}
        print(f"{name:15} {ms:.3f} {mc:.3f} {time_term:+.3f} {mean_term:+.3f} {time_term+mean_term:+.3f}",
              f"{reads['S']:.3f} {reads['C']:.3f}")
    print(f'total GiB_s  time {time_sum:+.3f}  mean {mean_sum:+.3f}  net {time_sum+mean_sum:+.3f}')
    print('graph   C incremental pages / handoff seconds in capture order')
    for pair in pairs:
        group = [c for c in cuts if c['variant'] == 'C' and c['scenario'] == pair['scenario']]
        print(pair['scenario'], *(f"{c['incremental_installed_pages']}/{int(c['handoff_ns'])/1e9:.4f}"
                                  for c in sorted(group, key=lambda c: int(c['save_start_ns']))))


def peak_sample(root, run):
    """Return the largest memory.current sample and concurrent event IDs only."""
    receipt = (root / run['receipt']).resolve(strict=True)
    if not receipt.is_relative_to(root.resolve()) or receipt.name != 'result.json':
        raise ValueError('invalid receipt path')
    result = json.loads(receipt.read_bytes())
    if any(result[k] != run[k] for k in ('run_id', 'scenario', 'variant', 'events_sha256')):
        raise ValueError('wrong receipt')
    monitor = (receipt.parent / 'monitor/host-timeseries.jsonl').resolve(strict=True)
    if not monitor.is_relative_to(receipt.parent):
        raise ValueError('invalid monitor path')
    with monitor.open() as stream:
        peak = max(map(json.loads, stream), key=lambda x: x['memory_current'])
    t = peak['monotonic_ns'] - result['rollout_start_monotonic_ns']
    events = [e['kind'] + '/' + e['event_id'] for e in result['events'] if e['start_ns'] <= t < e['end_ns']]
    return t, peak['memory_current'], peak['memory_stat'], events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--monitor-root', type=Path, help='read private peak samples only, without writing totals')
    args = parser.parse_args()
    pairs, metrics, cuts = load(args.folder)
    if args.monitor_root:
        print('graph  variant  second  sampled_GiB  file_GiB  anon_GiB  events')
        for r in metrics:
            if r['variant'] in 'SC':
                t, size, stat, events = peak_sample(args.monitor_root, r)
                print(r['scenario'], r['variant'], f'{t/1e9:.1f}',
                      *(f'{n/2**30:.3f}' for n in (size, stat['file'], stat['anon'])), *events)
        return
    data = list(summaries(metrics, cuts))
    with (args.folder / 'totals.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(data[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(data)
    for base in data[:2]:
        print('C vs', base['variant'], *(f"{k} {1-data[2][k]/base[k]:+.2%}" for k in
              ('mean_peak_gib', 'gib_s', 'elapsed_s', 'create_s', 'restore_ready_s', 'io_gib') if base[k]))
    diagnose(pairs, metrics, cuts)


if __name__ == '__main__':
    main()
