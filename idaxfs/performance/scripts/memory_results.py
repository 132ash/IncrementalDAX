#!/usr/bin/env python3
"""Summarize paired footprint trials without reading workload contents."""
import argparse
import json
from pathlib import Path
from statistics import median

MIB=1<<20


def metrics(r):
    out=dict(startup_s=r['startup_ns']/1e9)
    memory=r.get('memory',r.get('branch',{}).get('memory'))
    if memory:
        assert memory['partition_sum_bytes']==memory['expanded_physical_union_bytes']
        out['memory_mib']=memory['expanded_physical_union_bytes']/MIB
        out.update({f'memory_{k}_mib':v/MIB for k,v in memory['partition_bytes'].items()})
    if 'peak_cgroup_bytes' in r:out['peak_cgroup_mib']=r['peak_cgroup_bytes']/MIB
    if 'actions' in r:
        for a in r['actions']:
            assert a['exit_code']==0 and not a['timeout']
            out[a['name']+'_s']=a['elapsed_ns']/1e9
        out['tool_total_s']=sum(a['elapsed_ns'] for a in r['actions'])/1e9
    for a in r.get('access',[]):
        for k in ('cold','hot','mapping_cold'):
            if 'elapsed_ns' in a[k]:out[a['kind']+'_'+k+'_ms']=a[k]['elapsed_ns']/1e6
        if 'with_open_ns' in a['cold']:out[a['kind']+'_cold_with_open_ms']=a['cold']['with_open_ns']/1e6
    if 'requested_bytes' in r:
        out.update(sparse_cold_ms=r['cold']['elapsed_ns']/1e6,sparse_hot_ms=r['hot']['elapsed_ns']/1e6,
                   sparse_body_mib=r['host_body_cached_bytes']/MIB)
    if 'branch' in r:
        b=r['branch'];out['ready_s']=(b['save_ns']+b['restore_group_ns'])/1e9
        if 'complete_ready_ns' in b:
            out['complete_ready_s']=b['complete_ready_ns']/1e9
            for seconds in (.5,1,2,5):out[f'complete_wait_after_{seconds}s']=max(0,out['complete_ready_s']-seconds)
        if 'suffix_ns' in b:out['suffix_s']=b['suffix_ns']/1e9
        for k in ('first','repeat','tests','parent_unvisited'):
            if k in b['reads'][0]:out['branch_'+k+'_ms']=max(a[k]['elapsed_ns'] for a in b['reads'])/1e6
        for seconds in (.5,1,2,5):out[f'wait_after_{seconds}s']=max(0,out['ready_s']-seconds)
        for row in b['memory']['source_offset_comparison']:assert row['different_pfn_bytes']==0
    if 'registration_ready' in r:
        for k in ('ready','final'):
            out['descriptors_'+k+'_mib']=r['registration_'+k]['memmap']['metadata_bytes']/MIB
    control=r.get('controller_reclaim',r.get('branch',{}).get('controller_reclaim'))
    if control:out.update(controller_reclaimed_mib=control['released_rss_bytes']/MIB,controller_reclaim_cpu_ms=control['cpu_ns']/1e6,controller_reclaim_wall_ms=control['elapsed_ns']/1e6)
    if 'source_reclaim' in r:
        out['reclaim_cpu_ms']=sum(a['cpu_ns'] for a in r['source_reclaim'])/1e6
        out['reclaim_wall_ms']=sum(a['elapsed_ns'] for a in r['source_reclaim'])/1e6
        out['reclaimed_mib']=sum(a['released_bytes'] for a in r['source_reclaim'])/MIB
    for stopped in r.get('stopped',[]):
        if stopped.get('memmap'):assert stopped['memmap']['registered_pages']==0
    return out


def main():
    p=argparse.ArgumentParser();p.add_argument('root',type=Path);p.add_argument('--cache',type=Path)
    p.add_argument('--additional',type=Path,nargs='*',default=[],help='Additional paired runs, preserving each run as a separate batch')
    args=p.parse_args()
    rows=[]
    offset=0
    for batch,root in enumerate([args.root,*args.additional],1):
        pairs=[]
        for stage in ('app','app-branch','access','sparse','branch'):
            for path in sorted((root/stage).glob(stage+'-*.json')):
                parts=path.stem.split('-')
                if parts[-1] not in ('n0','native','overlaybd') or not parts[-2].isdigit():continue
                r=json.loads(path.read_text());pairs.append(r['pair'])
                rows.append(dict(stage=stage,pair=offset+r['pair'],batch=batch,original_pair=r['pair'],
                    variant=r['variant'],file=str(path),values=metrics(r)))
        offset+=max(pairs,default=0)
    cache={}
    if args.cache:
        for stage in ('app','app-branch'):
            paths=list((args.cache/stage).glob(stage+'-*-overlaybd.json'))
            if paths:cache[stage]=json.loads(paths[0].read_text())['common_cache']
    models=[]
    for native in rows:
        if native['variant']!='native' or native['stage'] not in cache:continue
        paired={r['variant']:r for r in rows if r['pair']==native['pair'] and r['stage']==native['stage']}
        if not {'n0','overlaybd'}.issubset(paired):continue
        n0=paired['n0']['values'];o=paired['overlaybd']['values'];n=native['values'];c=cache[native['stage']]
        duplicate=c['duplicate_bytes']/MIB
        same=o['memory_mib']-duplicate
        snapshot=same+n0['memory_snapshots_mib']-o['memory_snapshots_mib']
        target=snapshot+(128 if native['stage']=='app' else 256)
        components=dict(source_body=n['memory_source_body_mib']-o['memory_source_body_mib']-c['union_bytes']/MIB,
            other_workers=n['memory_other_workers_mib']-o['memory_other_workers_mib']+c['sum_bytes']/MIB,
            snapshots=n['memory_snapshots_mib']-n0['memory_snapshots_mib'],
            controller_auxiliary=n['memory_controller_auxiliary_mib']-o['memory_controller_auxiliary_mib'],
            source_index=n['memory_source_index_mib']-o['memory_source_index_mib'],
            other_backing=n['memory_other_backing_mib']-o['memory_other_backing_mib'])
        assert abs(sum(components.values())-(n['memory_mib']-snapshot))<.001
        models.append(dict(stage=native['stage'],pair=native['pair'],common_union_mib=c['union_bytes']/MIB,
            common_sum_mib=c['sum_bytes']/MIB,gap_components_mib=components,
            duplicate_mib=duplicate,ideal_same_mib=same,ideal_snapshot_mib=snapshot,target_mib=target,
            native_mib=n['memory_mib'],gap_same_mib=n['memory_mib']-same,gap_snapshot_mib=n['memory_mib']-snapshot,
            memory_pass=n['memory_mib']<=target,source_amplification=n['memory_source_body_mib']/(c['union_bytes']/MIB),
            shared_efficiency=(o['memory_mib']-n['memory_mib'])/duplicate if duplicate else None))
    summary={}
    ratios={}
    for stage in sorted({r['stage'] for r in rows}):
        summary[stage]={};ratios[stage]={}
        for variant in ('n0','native','overlaybd'):
            subset=[r['values'] for r in rows if r['stage']==stage and r['variant']==variant]
            if subset:summary[stage][variant]={k:median([r[k] for r in subset if k in r]) for k in sorted({k for r in subset for k in r})}
        for base in ('n0','overlaybd'):
            comparisons={}
            for n in [r for r in rows if r['stage']==stage and r['variant']=='native']:
                match=[r for r in rows if r['stage']==stage and r['variant']==base and r['pair']==n['pair']]
                if not match:continue
                for k,v in n['values'].items():
                    b=match[0]['values'].get(k)
                    if b and b>0:comparisons.setdefault(k,[]).append(v/b)
            ratios[stage][base]={k:dict(median=median(v),rounds=v) for k,v in comparisons.items()}
    output=dict(rows=rows,medians=summary,paired_ratios=ratios,models=models)
    (args.root/'summary.json').write_text(json.dumps(output,indent=2)+'\n')
    print(json.dumps(dict(medians=summary,models=models),indent=2))


if __name__=='__main__':main()
