#!/usr/bin/env python3
"""Paired trajectory summaries, per-tool rows, closure and cleanup checks."""
import argparse
import csv
import json
from pathlib import Path
import random
import re
from statistics import median
from bisect import bisect_right

PATTERN=re.compile(r'^(trajectory-(?:a|b|large))-(\d+)-(c0|c0-repeat|c1|overlaybd|p1|p2|p2fd|p3|p4|p4fd|p4flush|p4pipe|p4wb|prep-(?:off|record|sync|idle|runtime|combined))$')


def measured_cpu(path,record):
    if 'trajectory_cpu_us' in record:return record['trajectory_cpu_us']/1000
    t=record['trajectory']
    if 'end_ns' not in t:return None
    points=[json.loads(line) for line in path.with_name(path.stem+'-trend.jsonl').read_text().splitlines()]
    points.sort(key=lambda p:p['ns']);stamps=[p['ns'] for p in points]
    def at(stamp):
        n=max(0,min(len(points)-2,bisect_right(stamps,stamp)-1));a,b=points[n:n+2]
        fraction=max(0,min(1,(stamp-a['ns'])/max(1,b['ns']-a['ns'])))
        return a['cpu']['usage_usec']+fraction*(b['cpu']['usage_usec']-a['cpu']['usage_usec'])
    return (at(t['end_ns'])-at(t['end_ns']-record['trajectory_wall_ns']))/1000


def reporting_window_cpu(path,record):
    """Use the last 100 ms sample within the reporting window, before PFN observation."""
    finish=next((p for p in record['phases'] if p['name'] in ('suffix-complete','regression-complete')),None)
    measured=record.get('trajectory_cpu_us',record.get('regression_cpu_us'))
    if finish is None or measured is None:return {}
    points=[json.loads(line) for line in path.with_name(path.stem+'-trend.jsonl').read_text().splitlines()]
    points.sort(key=lambda p:p['ns'])
    target=finish['ns']+3_000_000_000
    index=bisect_right([p['ns'] for p in points],target)-1
    assert 0<=index<len(points),(path,target)
    end=points[index]
    assert 0<=target-end['ns']<=200_000_000,(path,target-end['ns'])
    result=dict(with_reporting_cpu_ms=(measured+end['cpu']['usage_usec']-finish['cpu']['usage_usec'])/1000)
    if 'host_cpu_ms' in record:
        result['with_reporting_host_cpu_ms']=record['host_cpu_ms']+(end['host_cpu']['active_ticks']-finish['host_cpu']['active_ticks'])*1000/finish['host_cpu']['hz']
    return result


def values(r):
    t=r['trajectory'];b=t['fanout'];m=b['memory']
    out=dict(ordinary_ms=t['ordinary_total_ns']/1e6,save_ms=b['save_ns']/1e6,
        ready_ms=b['complete_ready_ns']/1e6,tool_to_ready_ms=t['final_tool_to_ready_ns']/1e6,
        tools_ms=t['tool_total_ns']/1e6,suffix_ms=b['suffix_ns']/1e6,
        startup_ms=r['startup_ns']/1e6,
        memory_mib=m['expanded_physical_union_bytes']/(1<<20),peak_mib=r['peak_cgroup_bytes']/(1<<20),
        snapshot_mib=b['snapshot_bytes']/(1<<20),
        trajectory_ms=r.get('trajectory_wall_ns',r['startup_ns']+t['tool_total_ns']+t['ordinary_total_ns']+b['complete_ready_ns']+b['suffix_ns'])/1e6)
    if 'host_cpu_ms' in r:out['host_cpu_ms']=r['host_cpu_ms']
    out['restore_ms']=b['restore_group_ns']/1e6
    out['child_ready_slowest_ms']=max(x['ready_ns'] for x in b['restores'])/1e6
    for name,value in m['partition_bytes'].items():out[name+'_mib']=value/(1<<20)
    phases={p['name']:p for p in r['phases']}
    if 'trajectory_cpu_us' in r and 'observation-complete' in phases:
        finish=phases['suffix-complete'];observed=phases['observation-complete']
        out['observed_cpu_ms']=(r['trajectory_cpu_us']+observed['cpu']['usage_usec']-finish['cpu']['usage_usec'])/1000
        if 'host_cpu_ms' in r:
            out['observed_host_cpu_ms']=r['host_cpu_ms']+(observed['host_cpu']['active_ticks']-finish['host_cpu']['active_ticks'])*1000/finish['host_cpu']['hz']
    for row in t['tools']:
        n=row['tool_round'];out[f'tool{n}_ms']=row['host_ns']/1e6
        if 'checkpoint_ns' in row:out[f'cp{n}_ms']=row['checkpoint_ns']/1e6
    for name in ('first','repeat','tests','parent_unvisited'):
        if name not in b['reads'][0]:continue
        readings=[x[name].get('elapsed_ns',x[name].get('wall_ns',0)) for x in b['reads']]
        out[name+'_slowest_ms']=max(readings)/1e6
        if name!='parent_unvisited':out['child_'+name+'_slowest_ms']=max(readings[1:])/1e6
    return out


def summary(roots,baseline="c0",aliases=None):
    aliases=aliases or {}
    rows=[];tools=[]
    for batch,root in enumerate(roots):
        matrix=root/'matrix.json'
        accepted=[root/r['relative_output'] for r in json.loads(matrix.read_text())['jobs'] if r.get('returncode')==0] if matrix.exists() else None
        for path in sorted(root.rglob('trajectory-*.json')):
            if accepted is not None and not any(path.is_relative_to(folder) for folder in accepted):continue
            match=PATTERN.fullmatch(path.stem)
            if not match:continue
            stage,pair,variant=match.groups();r=json.loads(path.read_text())
            recorded_variant=variant;variant=aliases.get(variant,variant)
            b=r['trajectory']['fanout']
            closure=b['save_ns']-sum(b['save_breakdown'].values())
            assert abs(closure)<=max(1e6,b['save_ns']*.005),(path,closure)
            assert r['cold_body']['resident_bytes']==0,path
            for comparison in b['memory']['source_offset_comparison']:
                assert comparison['different_pfn_bytes']==0,(path,comparison)
            for child in b['restores']:
                restore=child['restore']
                if 'registration_validation' in restore:
                    assert restore['registration_validation']['covered'],path
                if 'prefault_input_bytes' in restore:
                    assert restore['prepared'].get('bytes',0)==restore['prefault_input_bytes'],path
            assert all(not x.get('memmap') or x['memmap']['registered_pages']==0 for x in r['stopped']),path
            for suffix,key,expected in [('cleanup','runtime_removed',True),('catalog-cleanup','open_artifact_fds',[])]:
                check=json.loads(path.with_name(path.stem+'-'+suffix+'.json').read_text())
                assert check[key]==expected,(path,check)
                assert not check.get('errors'),(path,check)
            assert not json.loads(path.with_name(path.stem+'-cgroup.json').read_text())['procs'].strip(),path
            metrics=values(r);cpu=measured_cpu(path,r)
            if cpu is not None:metrics['cpu_ms']=cpu
            metrics.update(reporting_window_cpu(path,r))
            rows.append(dict(batch=batch,stage=stage,pair=int(pair),variant=variant,recorded_variant=recorded_variant,path=str(path),
                values=metrics,save_closure_ns=closure))
            for row in r['trajectory']['tools']:
                tools.append(dict(batch=batch,stage=stage,repeat_id=int(pair),variant=variant,
                    tool_round=row['tool_round'],name=row['name'],host_ms=row['host_ns']/1e6,
                    checkpoint_ms=row.get('checkpoint_ns',0)/1e6,
                    changed_files=row.get('checkpoint',{}).get('catalog',{}).get('changed_files',0),
                    layout_ms=row.get('checkpoint',{}).get('catalog',{}).get('layout_ns',0)/1e6))
    groups={}
    for stage in sorted({r['stage'] for r in rows}):
        group=[r for r in rows if r['stage']==stage];absolute={};paired={}
        for variant in sorted({r['variant'] for r in group}):
            selected=[r['values'] for r in group if r['variant']==variant]
            keys=set.intersection(*(set(v) for v in selected))
            absolute[variant]={k:dict(median=median(v[k] for v in selected),min=min(v[k] for v in selected),
                max=max(v[k] for v in selected),samples=[v[k] for v in selected]) for k in sorted(keys)}
            pairs=[]
            for r in [r for r in group if r['variant']==variant]:
                base=next((b for b in group if b['variant']==baseline and (b['batch'],b['pair'])==(r['batch'],r['pair'])),None)
                if base:pairs.append((r,base))
            if not pairs:continue
            metrics={}
            for k in sorted(set.intersection(*(set(r['values'])&set(b['values']) for r,b in pairs))):
                ratios=[r['values'][k]/b['values'][k] for r,b in pairs if b['values'][k]>0]
                diffs=[r['values'][k]-b['values'][k] for r,b in pairs]
                rng=random.Random(20261129)
                bootstrap=sorted(median(rng.choices(ratios,k=len(ratios))) for _ in range(5000)) if ratios else []
                rng=random.Random(20261129)
                delta_bootstrap=sorted(median(rng.choices(diffs,k=len(diffs))) for _ in range(5000))
                metrics[k]=dict(median_ratio=median(ratios) if ratios else None,
                    median_delta=median(diffs),ratios=ratios,deltas=diffs,
                    upper95=bootstrap[int(.95*(len(bootstrap)-1))] if len(ratios)>=5 else None,
                    upper95_delta=delta_bootstrap[int(.95*(len(delta_bootstrap)-1))] if len(diffs)>=5 else None)
            paired[variant]=metrics
        groups[stage]=dict(absolute=absolute,paired=paired)
    return dict(rows=rows,groups=groups,variant_aliases=aliases),tools


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('roots',nargs='+',type=Path)
    p.add_argument('--output',required=True,type=Path);p.add_argument('--baseline',default='c0')
    p.add_argument('--alias',action='append',default=[],help='report label OLD:NEW; preserves original label and source path')
    args=p.parse_args()
    report,rows=summary(args.roots,args.baseline,dict(value.split(':',1) for value in args.alias));args.output.mkdir(parents=True,exist_ok=True)
    (args.output/'summary.json').write_text(json.dumps(report,indent=2)+'\n')
    if rows:
        with (args.output/'tools.csv').open('w') as stream:
            writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    for stage,group in report['groups'].items():
        for variant,metrics in group['absolute'].items():
            print(stage,variant,{k:round(metrics[k]['median'],3) for k in ('ordinary_ms','save_ms','ready_ms','tools_ms','suffix_ms','memory_mib','peak_mib')})


if __name__=='__main__':main()
