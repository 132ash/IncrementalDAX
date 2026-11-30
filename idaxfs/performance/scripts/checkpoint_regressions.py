#!/usr/bin/env python3
"""Paired startup/read and ordinary/shared write regressions with raw samples."""
import argparse
import csv
import json
from pathlib import Path
import random
import re
from statistics import median
from checkpoint_results import reporting_window_cpu

PATTERN=re.compile(r'^(startup-read|write-regression)-(\d+)-(c0|c1|overlaybd)$')


def metrics(record):
    out=dict(startup_ms=record['startup_ns']/1e6,peak_mib=record['peak_cgroup_bytes']/2**20)
    if 'regression_cpu_us' in record:out['cpu_ms']=record['regression_cpu_us']/1000
    if 'regression_wall_ns' in record:out['total_ms']=record['regression_wall_ns']/1e6
    if 'host_cpu_ms' in record:out['host_cpu_ms']=record['host_cpu_ms']
    if 'memory' in record:out['memory_mib']=record['memory']['expanded_physical_union_bytes']/2**20
    if 'combined_read' in record:
        r=record['combined_read']
        for key in ('mmap_cold','mmap_hot','remap','read_cold','sparse_cold','sparse_hot'):
            value=r[key];ns=value.get('elapsed_ns',value.get('wall_ns'))
            if key=='mmap_cold':ns=value['with_open_ns']
            out[key+'_ms']=ns/1e6
    else:
        for row in record['writes']:
            case=row['case'];prefix='-'.join(case[k] for k in ('kind','mode','sync'))
            out[prefix+'-postcut-read_ms']=row['after']['read_ns']/1e6
            for name,value in [('first',row['before']['iterations'][0]),('repeat',row['before']['iterations'][1]),('postcut',row['after']['iterations'][0])]:
                assert value['byte_equal'] and value['bytes']==case['size']
                expected=max(1,case['size']//(256<<10)) if case['sync']=='periodic' else 1
                assert len(value['sync_samples_ns'])==expected
                for component in ('write','sync','elapsed'):out[prefix+'-'+name+'-'+component+'_ms']=value[component+'_ns']/1e6
    return out


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('roots',nargs='+',type=Path)
    p.add_argument('--output',required=True,type=Path);args=p.parse_args();rows=[]
    for batch,root in enumerate(args.roots):
        matrix=root/'matrix.json'
        accepted=[root/r['relative_output'] for r in json.loads(matrix.read_text())['jobs'] if r.get('returncode')==0] if matrix.exists() else None
        for path in sorted(root.rglob('*.json')):
            if accepted is not None and not any(path.is_relative_to(folder) for folder in accepted):continue
            match=PATTERN.fullmatch(path.stem)
            if not match:continue
            stage,pair,variant=match.groups();r=json.loads(path.read_text())
            assert r['cold_body']['resident_bytes']==0
            assert all(not x.get('memmap') or x['memmap']['registered_pages']==0 for x in r['stopped'])
            for suffix,key,expected in [('cleanup','runtime_removed',True),('catalog-cleanup','open_artifact_fds',[])]:
                cleanup=json.loads(path.with_name(path.stem+'-'+suffix+'.json').read_text())
                assert cleanup[key]==expected and not cleanup.get('errors'),(path,cleanup)
            assert not json.loads(path.with_name(path.stem+'-cgroup.json').read_text())['procs'].strip(),path
            measured=metrics(r);measured.update(reporting_window_cpu(path,r))
            rows.append(dict(stage=stage,batch=batch,pair=int(pair),variant=variant,path=str(path),values=measured))
    groups={};csv_rows=[]
    for stage in sorted({r['stage'] for r in rows}):
        group=[r for r in rows if r['stage']==stage];absolute={};paired={}
        for variant in sorted({r['variant'] for r in group}):
            selected=[r for r in group if r['variant']==variant]
            keys=set.intersection(*(set(r['values']) for r in selected))
            absolute[variant]={k:dict(median=median(r['values'][k] for r in selected),
                min=min(r['values'][k] for r in selected),max=max(r['values'][k] for r in selected),
                samples=[r['values'][k] for r in selected]) for k in sorted(keys)}
            pairs=[(r,b) for r in selected for b in group if b['variant']=='c0' and (b['batch'],b['pair'])==(r['batch'],r['pair'])]
            if not pairs:continue
            paired[variant]={}
            for key in sorted(set.intersection(*(set(r['values'])&set(b['values']) for r,b in pairs))):
                ratios=[r['values'][key]/b['values'][key] for r,b in pairs]
                diffs=[r['values'][key]-b['values'][key] for r,b in pairs];rng=random.Random(20261129)
                boots=sorted(median(rng.choices(ratios,k=len(ratios))) for _ in range(5000))
                rng=random.Random(20261129)
                delta_boots=sorted(median(rng.choices(diffs,k=len(diffs))) for _ in range(5000))
                value=dict(median_ratio=median(ratios),median_delta=median(diffs),ratios=ratios,deltas=diffs,
                    upper95=boots[int(.95*(len(boots)-1))] if len(pairs)>=5 else None,
                    upper95_delta=delta_boots[int(.95*(len(delta_boots)-1))] if len(pairs)>=5 else None)
                paired[variant][key]=value
                csv_rows.append(dict(stage=stage,variant=variant,metric=key,median=absolute[variant][key]['median'],
                    ratio=value['median_ratio'],delta=value['median_delta'],upper95=value['upper95'],pairs=len(pairs)))
        groups[stage]=dict(absolute=absolute,paired=paired)
    args.output.mkdir(parents=True,exist_ok=True)
    (args.output/'summary.json').write_text(json.dumps(dict(rows=rows,groups=groups),indent=2)+'\n')
    if csv_rows:
        with (args.output/'metrics.csv').open('w') as f:
            writer=csv.DictWriter(f,fieldnames=list(csv_rows[0]));writer.writeheader();writer.writerows(csv_rows)
    print(len(rows),'samples verified',len(csv_rows),'paired metrics')


if __name__=='__main__':main()
