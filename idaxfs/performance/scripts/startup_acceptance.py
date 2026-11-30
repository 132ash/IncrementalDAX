#!/usr/bin/env python3
"""Paired startup acceptance, per-stage decomposition and targeted rerun signals."""
import argparse
import json
from pathlib import Path
import re
from statistics import median
from memory_results import metrics as previous_metrics

PATTERN=re.compile(r'^(app|app-branch|startup-read)-(\d+)-(s0|s1|overlaybd)$')
BUDGETS={
    'app':dict(startup_s=.85,shared_initialization_ms=300,first_tool_s=1.0,
        **{'import-cold_s':1.03,'import-hot_s':1.03,'tool_total_s':1.03,'checkpoint_ms':1.03}),
    'app-branch':dict(complete_ready_s=1.03,branch_first_ms=1.03,branch_repeat_ms=1.03,suffix_s=1.03),
    'startup-read':dict(mmap_with_open_ms=1.05,read_cold_ms=1.05,sparse_cold_ms=1.05,remap_ms=1.05)}


def values(record):
    result=previous_metrics(record)
    result['shared_initialization_ms']=record['shared_initialization_ns']/1e6
    result['manifest_load_ms']=record['manifest_load_ns']/1e6
    if 'first_tool_end_to_end_ns' in record:result['first_tool_s']=record['first_tool_end_to_end_ns']/1e9
    if 'checkpoint' in record:
        cp=record['checkpoint'];result['checkpoint_ms']=(cp['pause_ns']+cp.get('retirement',{}).get('elapsed_ns',0))/1e6
    if 'combined_read' in record:
        c=record['combined_read']
        result.update(mmap_with_open_ms=c['mmap_cold']['with_open_ns']/1e6,
            mmap_cold_ms=c['mmap_cold']['elapsed_ns']/1e6,read_cold_ms=c['read_cold']['elapsed_ns']/1e6,
            sparse_cold_ms=c['sparse_cold']['elapsed_ns']/1e6,remap_ms=c['remap']['elapsed_ns']/1e6)
        for key in ('mmap_cold_reset','read_cold_reset','sparse_cold_reset'):assert c[key]['resident_bytes']==0
        for row in (c['mmap_open']['cold'],c['read_cold']['cold'],c['sparse_open']['cold']):assert row['resident_bytes']==0
    profile=record.get('startup_profile',{})
    events=profile.get('events',[])
    def span(*names):return sum(e['wall_ns'] for e in events if e['name'] in names)/1e6
    result.update(session_ms=span('session.create'),backend_ms=span('backend.native','backend.overlaybd'),
        guest_ms=span('guest.create'),initial_catalog_ms=span('catalog.initial'),
        source_bind_ms=record['initial'].get('binding_ns',0)/1e6,
        source_resolve_ms=record['initial'].get('resolve_ns',0)/1e6,
        catalog_validation_ms=span('catalog.validate'),source_association_ms=span('catalog.associate'),
        publish_rpc_ms=span('guest.call:catalog-publish','guest.binary:catalog-load'),
        policy_ms=span('qmp:x-idax-source-policy','guest.call:catalog-policy-cache'),
        freeze_thaw_ms=span('guest.call:freeze','guest.call:thaw'),
        publication_batches=record['initial'].get('batches',0),
        publication_guest_ms=sum(e.get('guest_work_ns',0) for e in events
            if e['name'] in ('guest.call:catalog-publish','guest.binary:catalog-load'))/1e6)
    result['release_other_ms']=result['shared_initialization_ms']-result['manifest_load_ms']-result['initial_catalog_ms']-result['policy_ms'] if record['system']=='native' else 0
    result['control_send_bytes']=profile.get('control_channel',{}).get('send_bytes',0)
    result['startup_closure_error_ms']=record['startup_ns']/1e6-result['session_ms']-result['shared_initialization_ms']
    return result


def summarize(roots):
    rows=[];offsets={}
    for batch,root in enumerate(roots,1):
        maxima={}
        for path in sorted(root.rglob('*.json')):
            match=PATTERN.fullmatch(path.stem)
            if not match:continue
            stage,pair,variant=match.groups();pair=int(pair)
            record=json.loads(path.read_text())
            assert record['variant']==variant and record['pair']==pair
            assert not record.get('cold_manifest',{} ) or record['cold_manifest']['resident_bytes']==0
            assert record['cold_body']['resident_bytes']==0
            cleanup=path.with_name(path.stem+'-catalog-cleanup.json')
            if cleanup.exists():assert not json.loads(cleanup.read_text())['open_artifact_fds']
            rows.append(dict(stage=stage,pair=offsets.get(stage,0)+pair,batch=batch,original_pair=pair,
                variant=variant,path=str(path),configuration=record['configuration'],values=values(record)))
            maxima[stage]=max(maxima.get(stage,0),pair)
        for stage,value in maxima.items():offsets[stage]=offsets.get(stage,0)+value
    summaries={}
    for stage in sorted({r['stage'] for r in rows}):
        selected=[r for r in rows if r['stage']==stage]
        medians={}
        for variant in sorted({r['variant'] for r in selected}):
            chosen=[r['values'] for r in selected if r['variant']==variant]
            keys=set.intersection(*(set(r) for r in chosen))
            medians[variant]={key:median(r[key] for r in chosen) for key in sorted(keys)}
        pairs=[]
        for pair in sorted({r['pair'] for r in selected}):
            match={r['variant']:r['values'] for r in selected if r['pair']==pair}
            if not {'s0','s1'}.issubset(match):continue
            s0,s1=match['s0'],match['s1']
            ratios={key:s1[key]/s0[key] for key in s0.keys() & s1.keys() if s0[key]>0}
            deltas={key:s1[key]-s0[key] for key in s0.keys() & s1.keys()}
            if 'overlaybd' in match:ratios['startup_s1_over_o']=s1['startup_s']/match['overlaybd']['startup_s']
            outliers=[key for key,limit in BUDGETS[stage].items()
                if (s1[key]>limit if key=='shared_initialization_ms' else ratios[key]>limit)]
            for key,limit in ([('memory_mib',16 if stage=='app' else 32),('peak_cgroup_mib',32 if stage=='app' else 64)] if stage in ('app','app-branch') else []):
                if key in deltas and deltas[key]>limit:outliers.append(key)
            pairs.append(dict(pair=pair,ratios=ratios,deltas=deltas,over_budget=outliers))
        keys=set.intersection(*(set(r['ratios']) for r in pairs)) if pairs else set()
        ratios={key:median(r['ratios'][key] for r in pairs) for key in sorted(keys)}
        overlay=[r['ratios']['startup_s1_over_o'] for r in pairs if 'startup_s1_over_o' in r['ratios']]
        if overlay:ratios['startup_s1_over_o']=median(overlay)
        delta_keys=set.intersection(*(set(r['deltas']) for r in pairs)) if pairs else set()
        deltas={key:median(r['deltas'][key] for r in pairs) for key in sorted(delta_keys)}
        checks={key:dict(value=medians['s1'][key] if key=='shared_initialization_ms' else ratios[key],limit=limit)
            for key,limit in BUDGETS[stage].items() if 's1' in medians and (key=='shared_initialization_ms' or key in ratios)}
        if stage=='app' and overlay:checks['startup_s1_over_o']=dict(value=median(overlay),limit=1.10)
        for key,limit in ([('memory_mib',16 if stage=='app' else 32),('peak_cgroup_mib',32 if stage=='app' else 64)] if stage in ('app','app-branch') else []):
            if key in deltas:checks[key]=dict(value=deltas[key],limit=limit)
        for check in checks.values():check['passed']=check['value']<=check['limit']
        summaries[stage]=dict(samples={v:sum(r['variant']==v for r in selected) for v in medians},
            medians=medians,paired_median_ratios=ratios,paired_median_deltas=deltas,
            checks=checks,pairs=pairs)
    return dict(samples=rows,groups=summaries)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots',nargs='+',type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args();result=summarize(args.roots)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    for stage,group in result['groups'].items():
        print(stage,group['samples'])
        for key,row in group['checks'].items():print(key,round(row['value'],4),'<=',row['limit'],'PASS' if row['passed'] else 'EXCEEDS')

if __name__=='__main__':main()
