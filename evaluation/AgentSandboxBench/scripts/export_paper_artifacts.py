"""Audited small paper tables and vector plots; missing data remain visibly missing."""
import argparse
import csv
from collections import defaultdict
import io
import json
from pathlib import Path

from run_evaluation_matrix import statistics_of
from think_time import ThinkTimeInjector

LIMIT=1024*1024
FIGURES={
    'fig1_macro_memory':('total_host_pfn_bytes','file_cache_pfn_bytes'),
    'fig2_macro_latency_cpu':('tool_wall_s','lifecycle_s','guest_tool_cpu_s','host_total_cpu_s'),
    'fig3_rollout_modes':('memory_gib_seconds','lifecycle_fraction'),
    'fig4_density_pareto':('rollout_throughput_per_hour','p99_tool_latency_s'),
    'fig5_multigen_compaction':('idax_native_body_pfn_bytes','idax_native_index_pfn_bytes','ram_snapshot_backing_pfn_bytes'),
    'fig6_ablation':('total_host_pfn_bytes','tool_wall_s'),
    'fig7_ksm_isolation':('memory_current','ksmd_cpu_percent','normal_tool_latency_s'),
    'fig8_sensitivity':('total_host_pfn_bytes','tool_wall_s'),
}


def collect_records(root):
    root=Path(root);records=[];covered=[];expected=0;density=[]
    for path in sorted(root.rglob('matrix.json')):
        value=json.loads(path.read_text());covered.append(path.parent);expected+=len(value.get('cases',[]))
        for attempt in value['attempts']:
            result=dict(attempt.get('result',{}));case=attempt['case']
            # Older lock-rejected attempts predate rollout_started. Keep their
            # original receipt, and establish the unstarted scope from artifacts.
            directory=path.parent/f"attempt-{attempt['attempt']:04}"
            if (result.get('error')=="BlockingIOError(11, 'Resource temporarily unavailable')"
                    and set(result)=={'status','error','service_cleanup'}
                    and (directory/'request.json').is_file()
                    and not (directory/'service-identity.json').exists()
                    and json.loads((directory/'result.json').read_text())==result):
                result.update(rollout_started=False,execution_scope_evidence='writer lock rejected before service creation')
            result.update({k:case[k] for k in ('backend','workload','round','rollout','parameter','parameter_value','case_id','think_time','ksm','noisy_siblings') if k in case})
            result.update(status=attempt['status'],source=str(path.relative_to(root)),attempt=attempt['attempt'])
            records.append(result)
    for path in sorted(root.rglob('density.json')):
        if any(path.is_relative_to(directory) for directory in covered):continue
        value=json.loads(path.read_text());covered.append(path.parent);expected+=len(value['rows'])
        density.append(dict(source=str(path.relative_to(root)),**{k:value.get(k) for k in (
            'status','memory_cap_gib','max_oom_free_concurrency','max_sla_concurrency','stop_reason','density_is_lower_bound')}))
        for row in value['rows']:
            result=dict(row['result'],experiment='density',memory_cap_gib=value['memory_cap_gib'],
                source=str(path.relative_to(root))+'#N='+str(row['concurrency']))
            result.update({k:row[k] for k in ('concurrency','marginal_pfn_mib_per_vm','p99_tool_latency_s','oom_kill')})
            records.append(result)
    for path in sorted(root.rglob('result.json')):
        if any(path.is_relative_to(directory) for directory in covered):continue
        value=json.loads(path.read_text())
        if isinstance(value,dict) and 'mode' in value and 'tools' in value:
            value=dict(value,source=str(path.relative_to(root)));records.append(value);expected+=1
    return records,dict(expected_cases=expected,observed_cases=len({(r['source'],r.get('case_id')) for r in records}),
                        total_attempts=len(records),failed_attempts=sum(r.get('status')!='PASS' for r in records),density=density)


def audit_records(records, inventory=None):
    failures=[];groups=defaultdict(list)
    def fail(code,index,detail):failures.append(dict(code=code,record=index,detail=detail))
    for i,row in enumerate(records):
        cleanup=row.get('service_cleanup',{})
        required=('processes','ublk','source_fds','unexpected_vms','errors')
        if not cleanup.get('verified') or any(cleanup.get(k)!=[] for k in required):
            fail('cleanup_and_failures',i,'missing verified zero residual process/ublk/source FD/VM state')
        if row.get('status') not in ('PASS','FAIL'):
            fail('cleanup_and_failures',i,'unfinished raw attempt')
        if row.get('rollout_started') is False:
            if row.get('status')!='FAIL' or any(row.get(k) for k in ('guest_kernel_release','tools','observations','guest_capabilities','completed_rollouts')):
                fail('cleanup_and_failures',i,'unstarted attempt conflicts with observed rollout evidence')
            # There is no observed Guest kernel/CPU sample to certify. This
            # failure stays in measurements.csv and the raw attempt inventory.
            continue
        group=(row.get('workload'),row.get('rollout',row.get('mode')),row.get('round',1))
        groups[group].append((i,row))
        if not row.get('guest_kernel_release'):fail('kernel_consistency',i,'missing observed guest release')
        if any(type(row.get(k)) is not bool for k in ('body_direct_io','durable_flush')):
            fail('io_consistency',i,'missing explicit O_DIRECT/FLUSH flags')
        cpu=row.get('host_total_cpu',{})
        if not cpu.get('complete') or not {'vmm','broker','storage','ksmd'}<=cpu.get('components_usec',{}).keys() or cpu.get('usage_usec') is None:
            fail('host_cpu_complete',i,'missing complete cgroup + ksmd CPU account')
        if row.get('backend')=='overlaybd-ksm' and row.get('status')=='PASS':
            states=row.get('vmm_ksm_states',[])
            if not states or any(s.get('ksm_merge_any')!='yes' or s.get('ksm_mergeable')!='yes' for s in states):
                fail('host_cpu_complete',i,'missing observed VMM KSM enrollment')
        if row.get('mode')=='mcts-beam' or row.get('multigeneration') or row.get('search_history'):
            observations=row.get('observations',[])
            if not observations or any(any(o.get(k) is None for k in ('idax_native_body_pfn_bytes','ram_snapshot_backing_pfn_bytes')) for o in observations):
                fail('native_ram_split',i,'multi-generation native/RAM ledgers missing')
        if row.get('backend') in ('overlaybd-ksm','overlaybd-damon'):
            policy=row.get('think_time')
            try:
                think=ThinkTimeInjector(policy)
                if policy=='trace_recorded':positive=any(e.get('requested_ns',0)>0 for e in row.get('events',[]) if e.get('category')=='think_time_ns')
                else:positive=think.delay_ns('audit')>0
            except (TypeError,ValueError,AttributeError):positive=False
            if not positive:fail('think_time_recorded',i,'KSM/DAMON comparison needs nonzero recorded think time')
    for members in groups.values():
        if len({r.get('guest_kernel_release') for _,r in members})>1:
            for i,_ in members:fail('kernel_consistency',i,'guest kernels differ within comparison group')
        for key in ('body_direct_io','durable_flush'):
            if len({r.get(key) for _,r in members})>1:
                for i,_ in members:fail('io_consistency',i,key+' differs within comparison group')
    if not records or all(r.get('rollout_started') is False for r in records):
        fail('cleanup_and_failures',None,'no raw measurements')
    if inventory:
        if inventory.get('total_attempts')!=len(records) or inventory.get('failed_attempts')!=sum(r.get('status')!='PASS' for r in records):
            fail('cleanup_and_failures',None,'raw failed samples silently omitted')
        if inventory.get('observed_cases',0)<inventory.get('expected_cases',0):
            fail('cleanup_and_failures',None,'planned cases remain unmeasured')
    return dict(status='FAIL' if failures else 'PASS',failures=failures,records=len(records),
                unstarted_attempts=sum(r.get('rollout_started') is False for r in records),
                gates=['kernel_consistency','io_consistency','host_cpu_complete','native_ram_split','think_time_recorded','cleanup_and_failures'])


def flattened(row):
    value={k:row.get(k) for k in ('backend','workload','round','status','source','parameter','parameter_value','memory_mib','branch_type','monitor_profile','think_time','concurrency','memory_cap_gib','noisy_siblings','marginal_pfn_mib_per_vm','oom_kill')}
    value['rollout']=row.get('rollout',row.get('mode'))
    value['execution_stage']='not_started' if row.get('rollout_started') is False else 'rollout'
    value['terminal_sample_policy']=row.get('terminal_sample_policy','legacy')
    value.update({k:row.get(k) for k in ('image_prewarm_elapsed_ns','pre_run_backing_resident_bytes','pfn_pool_prewarm_ns')})
    value['ksm_policy']=row.get('ksm',row.get('ksm_policy'))
    value['image_digest']=row.get('image',{}).get('digest')
    value['workload_config']=json.dumps(row.get('workloads',[]),sort_keys=True,separators=(',',':'))
    observations=row.get('observations',[])
    for key in ('total_host_pfn_bytes','file_cache_pfn_bytes','idax_native_body_pfn_bytes','idax_native_index_pfn_bytes','ram_snapshot_backing_pfn_bytes'):
        values=[r[key] for r in observations if r.get(key) is not None];value[key]=max(values) if values else None
    timing=row.get('timing',{});elapsed=row.get('elapsed_ns',0)
    measured_elapsed=row.get('elapsed_excluding_observer_ns',elapsed)
    value.update(tool_wall_s=timing.get('tool_wall_ns',0)/1e9,lifecycle_s=timing.get('lifecycle_ns',0)/1e9,
                 host_total_cpu_s=row['host_total_cpu']['usage_usec']/1e6 if row.get('host_total_cpu',{}).get('usage_usec') is not None else None,
                 memory_gib_seconds=row.get('memory_gib_seconds'),memory_peak_bytes=row.get('memory_peak_bytes'),
                 elapsed_s=elapsed/1e9,elapsed_excluding_observer_s=measured_elapsed/1e9,
                 monitor_pause_s=timing.get('monitor_pause_ns',0)/1e9,think_time_s=timing.get('think_time_ns',0)/1e9,
                 guest_tool_cpu_s=sum(t['result'].get('guest_tool_cpu_s',0) for t in row.get('tools',[]) if not t.get('cache_hit')),
                 lifecycle_fraction=timing.get('lifecycle_ns',0)/timing['accounted_ns'] if timing.get('accounted_ns') else None,
                 rollout_throughput_per_hour=row.get('completed_rollouts',0)*3600e9/elapsed if elapsed else None,
                 throughput_excluding_observer_per_hour=row.get('completed_rollouts',0)*3600e9/measured_elapsed if measured_elapsed else None)
    latencies=[t['result']['tool_wall_ns']/1e9 for t in row.get('tools',[]) if t.get('result',{}).get('tool_wall_ns') is not None and not t.get('cache_hit') and not t.get('replay_for_restore')]
    value['p99_tool_latency_s']=statistics_of(latencies)['p99']
    return value


def bounded_write(path,text):
    if len(text.encode())>=LIMIT:raise ValueError('paper artifact exceeds strict 1 MiB bound: '+str(path))
    Path(path).write_text(text)


def write_csv_parts(path,rows):
    keys=sorted({k for r in rows for k in r}) or ['status'];parts=[];chunk=[]
    def encode(values):
        stream=io.StringIO();writer=csv.DictWriter(stream,fieldnames=keys);writer.writeheader();writer.writerows(values);return stream.getvalue()
    for row in rows:
        if len(encode(chunk+[row]).encode())>=LIMIT:
            if not chunk:raise ValueError('one paper CSV row exceeds 1 MiB')
            parts.append(encode(chunk));chunk=[]
        chunk.append(row)
    parts.append(encode(chunk))
    paths=[]
    for i,text in enumerate(parts):
        dest=path if len(parts)==1 else path.with_name(path.stem+f'.part-{i+1:03}'+path.suffix)
        bounded_write(dest,text);paths.append(dest.name)
    return paths


def figure_rows(name,records):
    rows=[]
    for raw in records:
        if raw.get('status')!='PASS':continue
        flat=flattened(raw)
        if name=='fig7_ksm_isolation':
            rows.extend(dict(flat,**r) for r in raw.get('convergence',[]))
            rows.extend(dict(flat,normal_tool_latency_s=r['latency_s'],probability=r['probability'],
                             noisy_siblings=raw['isolation']['noisy_siblings']) for r in raw.get('isolation',{}).get('cdf',[]))
        elif name=='fig8_sensitivity':
            if raw.get('parameter'):rows.append(flat)
        elif name=='fig4_density_pareto':
            if raw.get('experiment')=='density' and raw.get('concurrency'):rows.append(flat)
        elif name=='fig6_ablation':
            if not raw.get('experiment') and raw.get('backend') in ('overlaybd-preserve','idax-static-base','idax-no-zeroed','idax-no-handoff','idax-full-suffix','idax-full'):rows.append(flat)
        elif name=='fig5_multigen_compaction':
            if raw.get('mode')=='mcts-beam' or raw.get('multigeneration'):
                for i,observation in enumerate(raw.get('observations',[])):
                    values={k:observation.get(k) for k in FIGURES[name]}
                    label=observation.get('label','')
                    generation=int(label.rsplit('_',1)[-1]) if label.startswith('after_generation_') else observation.get('generation')
                    if generation is not None:rows.append(dict(flat,**values,label=label,generation=generation,observation_index=i))
        elif not raw.get('experiment') and not raw.get('parameter'):rows.append(flat)
    if name=='fig7_ksm_isolation':
        groups=defaultdict(list)
        for row in rows:
            if row.get('normal_tool_latency_s') is not None:
                groups[tuple(row.get(k) for k in ('backend','workload','rollout','ksm_policy','noisy_siblings'))].append(row)
        for group in groups.values():
            ordered=sorted(row['normal_tool_latency_s'] for row in group)
            ranks={v:(i+1)/len(ordered) for i,v in enumerate(ordered)}
            for row in group:row['probability']=ranks[row['normal_tool_latency_s']]
    return rows


def aggregate_rows(rows):
    groups=defaultdict(list)
    keys=('backend','workload','rollout','memory_mib','branch_type','monitor_profile','think_time','workload_config',
          'parameter','parameter_value','ksm_policy','concurrency','noisy_siblings','terminal_sample_policy')
    for row in rows:
        groups[tuple(row.get(k) for k in keys)].append(row)
    result=[]
    for key,values in groups.items():
        numeric={k for row in values for k,v in row.items() if isinstance(v,(int,float)) and k not in keys and k!='round'}
        for metric in sorted(numeric):
            result.append(dict(zip(keys,key),metric=metric,**statistics_of([v.get(metric) for v in values])))
    return result


def plot_figure(name,rows,output):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from run_evaluation_matrix import percentile
    def label(row):
        fields=('backend','workload','rollout','ksm_policy','noisy_siblings','terminal_sample_policy')
        return ' / '.join(str(row[k]) for k in fields if row.get(k) is not None)
    def empty(axis):
        axis.text(.5,.5,'No observations',ha='center',va='center',transform=axis.transAxes)
        axis.set_xticks([]);axis.set_yticks([])
    def trend(axis,values,xkey,metric):
        groups=defaultdict(list)
        for row in values:
            if row.get(xkey) is not None and row.get(metric) is not None:groups[label(row)].append(row)
        if not groups:empty(axis)
        for name,group in sorted(groups.items()):
            points=defaultdict(list)
            for row in group:points[row[xkey]].append(row[metric])
            x=sorted(points);axis.plot(x,[statistics_of(points[t])['median'] for t in x],marker='.',label=name)
            axis.fill_between(x,[percentile(points[t],.25) for t in x],[percentile(points[t],.75) for t in x],alpha=.12)
        axis.set_xlabel(xkey);axis.set_ylabel(metric);axis.grid(alpha=.2)
        if groups:axis.legend(fontsize=6)
    metrics=FIGURES[name]
    if name=='fig8_sensitivity':
        from run_sensitivity_and_isolation import PARAMETERS
        figure,axes=plt.subplots(2,4,figsize=(18,7),squeeze=False)
        for column,parameter in enumerate(PARAMETERS):
            for row,metric in enumerate(metrics):
                trend(axes[row,column],[v for v in rows if v.get('parameter')==parameter],'parameter_value',metric)
                axes[row,column].set_title(parameter,fontsize=9)
    elif name=='fig4_density_pareto':
        figure,axes=plt.subplots(1,2,figsize=(11,4),squeeze=False)
        # Actual measured candidates only. No extrapolated saturation point.
        trend(axes[0,0],rows,'total_host_pfn_bytes','rollout_throughput_per_hour')
        trend(axes[0,1],rows,'concurrency','p99_tool_latency_s')
        for row in rows:
            if row.get('total_host_pfn_bytes') is not None and row.get('rollout_throughput_per_hour') is not None:
                axes[0,0].annotate('N='+str(row['concurrency']),(row['total_host_pfn_bytes'],row['rollout_throughput_per_hour']),fontsize=6)
    elif name=='fig7_ksm_isolation':
        figure,axes=plt.subplots(1,3,figsize=(15,4),squeeze=False)
        trend(axes[0,0],rows,'t_seconds','memory_current')
        trend(axes[0,1],rows,'t_seconds','ksmd_cpu_percent')
        trend(axes[0,2],rows,'normal_tool_latency_s','probability')
        axes[0,2].set_ylim(0,1);axes[0,2].set_title('Normal sibling latency CDF')
    else:
        figure,axes=plt.subplots(1,len(metrics),figsize=(5*len(metrics),3.6),squeeze=False)
        for axis,metric in zip(axes[0],metrics):
            if name=='fig5_multigen_compaction':
                trend(axis,rows,'generation',metric);continue
            groups=defaultdict(list)
            for row in rows:
                if row.get(metric) is not None:groups[label(row)].append(row[metric])
            if not groups:empty(axis)
            for i,(key,values) in enumerate(sorted(groups.items())):
                stats=statistics_of(values)
                axis.errorbar(i,stats['median'],yerr=[[stats['median']-stats['min']],[stats['max']-stats['median']]],fmt='o',label=key)
            axis.set_xticks([]);axis.set_title(metric,fontsize=10);axis.grid(alpha=.2)
            if groups:axis.legend(fontsize=6,loc='best')
    figure.tight_layout()
    for suffix in ('svg','pdf'):
        path=output/(name+'.'+suffix);figure.savefig(path)
        if path.stat().st_size>=LIMIT:raise ValueError('vector artifact exceeds 1 MiB: '+str(path))
    plt.close(figure)


def export(records,output,*,audit=False,inventory=None):
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    report=audit_records(records,inventory);files=[]
    # Even a failed audit produces a reviewable report and retains failed attempts.
    files.extend(write_csv_parts(output/'measurements.csv',[flattened(r) for r in records]))
    files.extend(write_csv_parts(output/'audit.csv',report['failures']))
    files.extend(write_csv_parts(output/'statistics.csv',aggregate_rows([flattened(r) for r in records if r.get('status')=='PASS'])))
    if inventory and inventory.get('density'):files.extend(write_csv_parts(output/'density-summary.csv',inventory['density']))
    manifest=dict(status=report['status'] if audit else 'UNAUDITED',records=len(records),failed_samples=sum(r.get('status')!='PASS' for r in records),figures={})
    for name in FIGURES:
        rows=figure_rows(name,records);files.extend(write_csv_parts(output/(name+'.csv'),rows))
        plot_figure(name,rows,output);manifest['figures'][name]=dict(rows=len(rows),status='OBSERVED' if rows else 'NO_DATA')
    manifest['tables']=files
    bounded_write(output/'summary.json',json.dumps(manifest,indent=2)+'\n')
    bounded_write(output/'summary.md',f"Paper export: {manifest['status']}\n\nRaw attempts: {len(records)}; failed attempts retained: {manifest['failed_samples']}.\n\n"+
        '\n'.join(f"- {name}: {row['status']} ({row['rows']} rows)" for name,row in manifest['figures'].items())+'\n')
    return dict(manifest=manifest,audit=report)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results',type=Path,required=True);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--audit',action='store_true')
    args=parser.parse_args(argv);records,inventory=collect_records(args.results)
    value=export(records,args.output,audit=args.audit,inventory=inventory)
    print('status='+value['manifest']['status']);return 1 if args.audit and value['audit']['status']!='PASS' else 0


if __name__=='__main__':raise SystemExit(main())
