#!/usr/bin/env python3
"""Recompute C1/OverlayBD comparisons from complete same-batch pairs.

The old summary files select samples only; every metric is read from the raw
record. Unpaired samples remain listed, and are never mixed into paired medians.
"""
import argparse
import csv
import json
from pathlib import Path
import re
from statistics import median

from checkpoint_results import values as trajectory_values
from checkpoint_regressions import metrics as regression_values

ROOT = Path(__file__).resolve().parents[2]
GIB = 1 << 30
MIB = 1 << 20


def load(path):
    return json.loads(path.read_text())


def validate(path, record):
    assert record['cold_body']['resident_bytes'] == 0, path
    assert all(not s.get('memmap') or s['memmap']['registered_pages'] == 0
               for s in record['stopped']), path
    for suffix, key, expected in [('cleanup', 'runtime_removed', True),
                                  ('catalog-cleanup', 'open_artifact_fds', [])]:
        row = load(path.with_name(path.stem+f'-{suffix}.json'))
        assert row[key] == expected and not row.get('errors'), (path, row)
    assert not load(path.with_name(path.stem+'-cgroup.json'))['procs'].strip(), path
    for group in record['final_data_fds']:
        assert group['files'] and all(f['direct'] for f in group['files']), path


def trend_metrics(path, start, end):
    points = [json.loads(line) for line in
              path.with_name(path.stem+'-trend.jsonl').read_text().splitlines()]
    points.sort(key=lambda p: p['ns'])
    total = covered = 0
    for a, b in zip(points, points[1:]):
        left, right = max(start, a['ns']), min(end, b['ns'])
        if left >= right:
            continue
        span = b['ns']-a['ns']
        va = a['current']+(b['current']-a['current'])*(left-a['ns'])/span
        vb = a['current']+(b['current']-a['current'])*(right-a['ns'])/span
        total += (va+vb)/2*(right-left)
        covered += right-left
    assert covered == end-start, (path, covered, end-start)
    return {'cgroup_gib_seconds': total/1e9/GIB}


def memory_metrics(memory):
    out={name+'_mib':value/MIB for name,value in memory['partition_bytes'].items()}
    assert memory['partition_sum_bytes']==memory['expanded_physical_union_bytes']
    layers={}
    for f in memory['files']:
        path=Path(f['path'])
        if path.suffix in ('.data','.index','.nodes') and path.name not in ('base.data','base.index'):
            layers[(f['device'],f['inode'])]=f
    out['layer_allocated_mib']=sum(f['allocated_bytes'] for f in layers.values())/MIB
    out['process_page_tables_mib']=sum(p.get('host_page_table_bytes',0) for p in memory['processes'])/MIB
    return out


def replay_values(path, r):
    t = r['replay']
    finish = next(p for p in r['phases'] if p['name'] in ('replay-complete', 'suffix-complete'))
    out = dict(startup_ms=r['startup_ns']/1e6, task_ready_ms=t['task_ready_ns']/1e6,
        first_tool_ms=t['first_tool_end_ns']/1e6, total_ms=t['wall_ns']/1e6,
        parent_tools_ms=t['parent']['tool_ns']/1e6,
        ordinary_ms=t['ordinary_total_ns']/1e6,
        ordinary_count=len(t['checkpoints']),
        memory_mib=t['memory']['expanded_physical_union_bytes']/MIB,
        peak_mib=finish['cgroup_peak_bytes']/MIB,
        sample_peak_mib=r['peak_cgroup_bytes']/MIB,
        cpu_ms=r['replay_cpu_us']/1000)
    out.update(memory_metrics(t['memory']))
    cps = [(c['end_ns']-c['start_ns'])/1e6 for c in t['checkpoints']]
    out.update(checkpoint_median_ms=median(cps), checkpoint_max_ms=max(cps))
    for segment in {a['segment'] for a in t['parent']['actions']}:
        out[segment+'_ms'] = sum(a['host_ns'] for a in t['parent']['actions'] if a['segment']==segment)/1e6
    b = t['fanout']
    if b:
        out.update(save_ms=b['save_ns']/1e6, restore_ms=b['restore_group_ns']/1e6,
            ready_ms=b['complete_ready_ns']/1e6, suffix_ms=b['suffix_ns']/1e6,
            snapshot_mib=b['snapshot_bytes']/MIB,
            child_first_ms=max(x['actions'][0]['host_ns'] for x in b['reads'][1:])/1e6,
            child_ready_ms=max(x['ready_ns'] for x in b['restores'])/1e6,
            child_prefault_ms=max(x['restore']['prefault_ns'] for x in b['restores'])/1e6,
            child_load_ms=max(x['restore']['load_ns'] for x in b['restores'])/1e6)
        for continuation in b['reads']:
            out[continuation['role']+'_suffix_ms'] = continuation['wall_ns']/1e6
        assert abs(b['save_ns']-sum(b['save_breakdown'].values())) <= max(1e6, .005*b['save_ns'])
    for p in t['memory'].get('source_offset_comparison') or []:
        assert p['different_pfn_bytes'] == 0, (path, p)
    out.update(trend_metrics(path, t['start_ns'], t['end_ns']))
    return out


def actions(record):
    t = record['replay']
    result = list(t['parent']['actions'])
    if t['fanout']:
        for continuation in t['fanout']['reads']:
            result.extend(continuation['actions'])
    return result


def summarize(rows):
    groups, unpaired = {}, []
    for group in sorted({r['group'] for r in rows}):
        selected = [r for r in rows if r['group']==group]
        pairs = []
        identities = sorted({(r['batch'], r['pair']) for r in selected})
        for identity in identities:
            matches = {r['variant']: r for r in selected if (r['batch'], r['pair'])==identity}
            assert len(matches)==sum((r['batch'],r['pair'])==identity for r in selected), (group, identity)
            if set(matches) != {'c1', 'overlaybd'}:
                unpaired.extend(r['path'] for r in matches.values())
                continue
            pairs.append((matches['c1'], matches['overlaybd']))
        if not pairs:
            continue
        keys = sorted(set.intersection(*(set(a['values']) & set(b['values']) for a,b in pairs)))
        metrics = {}
        for key in keys:
            av = [a['values'][key] for a,b in pairs]
            bv = [b['values'][key] for a,b in pairs]
            ratios = [a/b for a,b in zip(av,bv) if b != 0]
            metrics[key] = dict(n=len(pairs), idax_median=median(av), overlaybd_median=median(bv),
                idax_min=min(av), idax_max=max(av), overlaybd_min=min(bv), overlaybd_max=max(bv),
                paired_ratio=median(ratios) if ratios else None,
                paired_delta=median(a-b for a,b in zip(av,bv)), idax_samples=av, overlaybd_samples=bv)
        groups[group] = dict(pairs=[dict(batch=a['batch'], pair=a['pair'], idax=a['path'], overlaybd=b['path'])
                                     for a,b in pairs], metrics=metrics)
    return groups, unpaired


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--replays', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--markdown', type=Path)
    p.add_argument('--plot-dir', type=Path)
    args = p.parse_args()
    rows, tool_rows, audits = [], [], []
    checkpoint_root = ROOT/'performance/data/20261129-checkpoint-latency'
    for name, kind in [('final-confirmation-summary','trajectory'), ('final-regression-summary','regression')]:
        selection = load(checkpoint_root/name/'summary.json')
        for row in selection['rows']:
            if row['variant'] not in ('c1','overlaybd'):
                continue
            # Permit relocation of this repository without relying on the old absolute prefix.
            relative = row['path'].split('/performance/data/', 1)[1]
            path = ROOT/'performance/data'/relative
            r = load(path)
            validate(path, r)
            values = trajectory_values(r) if kind=='trajectory' else regression_values(r)
            memory = r['trajectory']['fanout']['memory'] if kind=='trajectory' else r['memory']
            values.update(memory_metrics(memory))
            if kind=='trajectory':
                values['cpu_ms'] = r['trajectory_cpu_us']/1000
                end = r['trajectory']['end_ns']
                values.update(trend_metrics(path, end-r['trajectory_wall_ns'], end))
            rows.append(dict(group=row['stage'], batch=f'{name}:{row["batch"]}', pair=row['pair'],
                variant=row['variant'], path=str(path.relative_to(ROOT)), values=values))
    pattern = re.compile(r'agent-replay-(\d+)-(c1|overlaybd)\.json')
    for path in sorted(args.replays.rglob('agent-replay-*.json')):
        match = pattern.fullmatch(path.name)
        if not match:
            continue
        r = load(path)
        validate(path, r)
        t = r['replay']
        relative = path.resolve().relative_to(args.replays.resolve())
        batch = str(relative.parent)
        group = t['task']+'-'+t['mode']
        rows.append(dict(group=group, batch=batch, pair=int(match[1]), variant=match[2],
            path=str(path.resolve().relative_to(ROOT)), values=replay_values(path, r)))
        observed = actions(r)
        audits.append(dict(path=str(path), actions=len(observed), expected_exit_mismatches=[
            dict(role=a['role'], segment=a['segment'], step=a['step'], expected=a['expected_exit'],
                 actual=a['tool']['exit_code']) for a in observed if not a['expected_exit_matches']]))
        for a in observed:
            tool_rows.append(dict(group=group, batch=batch, pair=int(match[1]), variant=match[2],
                role=a['role'], segment=a['segment'], step=a['step'], host_ms=a['host_ns']/1e6,
                guest_ms=a['tool']['elapsed_ns']/1e6, expected_exit=a['expected_exit'],
                exit_code=a['tool']['exit_code'], expected_exit_matches=a['expected_exit_matches']))
    groups, unpaired = summarize(rows)
    artifact_checks = []
    for group, summary in groups.items():
        if not group.endswith(('-single','-early')):
            continue
        for pair in summary['pairs']:
            a, b = (ROOT/pair[k] for k in ('idax','overlaybd'))
            ar, br = load(a), load(b)
            aa, ba = actions(ar), actions(br)
            assert [(x['role'],x['segment'],x['step'],x['command']) for x in aa] == [
                (x['role'],x['segment'],x['step'],x['command']) for x in ba], pair
            exit_diffs = [dict(role=x['role'],segment=x['segment'],step=x['step'],
                idax=x['tool']['exit_code'],overlaybd=y['tool']['exit_code'],
                stdout_equal=x['tool']['stdout']==y['tool']['stdout'],
                stderr_equal=x['tool']['stderr']==y['tool']['stderr']) for x,y in zip(aa,ba)
                if x['tool']['exit_code'] != y['tool']['exit_code']]
            for av, bv in zip(ar['replay']['verification'], br['replay']['verification']):
                af, bf = load(a.parent/av['artifact']), load(b.parent/bv['artifact'])
                names = sorted(set(af)|set(bf))
                differences = [name for name in names if af.get(name) != bf.get(name)]
                artifact_checks.append(dict(group=group,pair=pair['pair'],role=av['role'],
                    files=len(names),byte_equal=not differences,differences=differences,exit_differences=exit_diffs))
    args.output.mkdir(parents=True, exist_ok=True)
    report = dict(schema_version=1, pairing='same batch, task, mode and round; complete C1/OverlayBD pairs only',
        measurement_scope='Task ends at the final required checkpoint or all branch suffixes completing; shutdown and cleanup latency are excluded.',
        rows=rows, groups=groups, unpaired_samples=unpaired, action_audits=audits, artifact_checks=artifact_checks)
    (args.output/'summary.json').write_text(json.dumps(report,indent=2)+'\n')
    csv_rows = [dict(group=group,metric=metric,**{k:v for k,v in values.items() if not k.endswith('_samples')})
                for group,data in groups.items() for metric,values in data['metrics'].items()]
    for filename, data in [('metrics.csv',csv_rows),('tools.csv',tool_rows)]:
        if data:
            with (args.output/filename).open('w') as stream:
                writer=csv.DictWriter(stream,fieldnames=list(data[0]));writer.writeheader();writer.writerows(data)
    if args.markdown:
        from agent_comparison_document import render
        render(report,args.markdown)
    if args.plot_dir:
        from agent_comparison_document import plot
        plot(report,args.plot_dir)
    print(json.dumps(dict(samples=len(rows),groups={k:len(v['pairs']) for k,v in groups.items()},
        unpaired=len(unpaired),artifact_differences=[r for r in artifact_checks if not r['byte_equal']]),indent=2))


if __name__ == '__main__':
    main()
