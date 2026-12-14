"""Audited small paper tables and vector plots; missing data remain visibly missing."""
import argparse
import csv
from collections import defaultdict
import io
import json
from pathlib import Path
import textwrap

from run_evaluation_matrix import statistics_of
from think_time import ThinkTimeInjector
from evaluation.rollout.backends import A_DEFAULTS, GUEST_LIMITS, MAIN_BACKENDS
from evaluation.rollout.comparison import eligible, paired_rows, policy_error, verification_index, verification_run
from evaluation.rollout.events import identity
from evaluation.rollout.matrix import validate_receipt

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


def collect_records(root,verification_results=None):
    root=Path(root);records=[];covered=[];expected=0;density=[]
    if verification_results is not None:
        a,b=root.resolve(),Path(verification_results).resolve()
        if a.is_relative_to(b) or b.is_relative_to(a):
            raise ValueError('results and verification results directories must not overlap')
        measurements,inventory=collect_records(a)
        checks,extra=collect_records(b)
        if not checks or any(r.get('source_split')!='live_llm' or r.get('monitor_profile')!='light'
                             or r.get('verify') is not True for r in checks):
            raise ValueError('verification results must contain light --verify live campaigns only')
        for row in checks:row['source']='verification/'+row['source']
        return measurements+checks,{k:v+extra[k] for k,v in inventory.items()}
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
            if 'campaign_identity' in case and (attempt['status']=='PASS' or result.get('rollout_started')):
                try:
                    validate_receipt(case,result)
                    if result.get('status')!=attempt['status']:raise ValueError('attempt status differs')
                    if case.get('source')=='live_llm':
                        if (case not in value['cases'] or
                                identity({k:v for k,v in case.items() if k!='case_id'})[:20]!=case['case_id'] or
                                identity(value.get('context',{}).get('campaign'))!=case['campaign_identity']):
                            raise ValueError('different live campaign or planned case')
                        if result.get('monitor_profile')!=case['monitor_profile']:
                            raise ValueError('different observed monitor profile')
                except ValueError as exc:
                    result.update(receipt_error=str(exc),replay_equivalent=False)
            result.update({k:case[k] for k in ('backend','workload','round','rollout','parameter','parameter_value','case_id','think_time','ksm','noisy_siblings',*A_DEFAULTS) if k in case})
            if 'campaign_identity' in case:
                result.update({k:case.get(k) for k in ('events_sha256','campaign_id','campaign_identity',
                    'resources','host_id','config_id','cold','verify','monitor_profile','memory_cap_gib')})
                result.update(trace_version=2,source_split=case['source'],cache_enabled=case['cache'])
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
        if row.get('receipt_error'):fail('campaign_evidence',i,row['receipt_error'])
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
        if row.get('trace_version')==2:
            if row.get('status')=='PASS':
                error = policy_error(row)
                if error:fail('campaign_evidence',i,error)
                for k in ('run_id','host_id','config_id','events_sha256','build_id','guest_kernel_release','replay_equivalent'):
                    if not row.get(k):fail('campaign_evidence',i,'missing '+k)
                if row.get('verify') and row.get('verified_rollouts')!=row.get('expected_rollouts'):
                    fail('verification_coverage',i,'incomplete terminal verification')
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


def flattened(row,index=None):
    value={k:row.get(k) for k in ('backend','workload','round','status','source','parameter','parameter_value','memory_mib','branch_type','monitor_profile','think_time','concurrency','memory_cap_gib','noisy_siblings','marginal_pfn_mib_per_vm','oom_kill')}
    value['rollout']=row.get('rollout',row.get('mode'))
    value['execution_stage']='not_started' if row.get('rollout_started') is False else 'rollout'
    value['terminal_sample_policy']=row.get('terminal_sample_policy','v2' if row.get('trace_version')==2 else 'legacy')
    value.update({k:row.get(k) for k in ('image_prewarm_elapsed_ns','pre_run_backing_resident_bytes','pfn_pool_prewarm_ns','peak_live')})
    for kind in ('overlaybd','native_base','other'):
        counts=(row.get('pre_run_backing_by_kind') or {}).get(kind,{})
        for key in ('resident_bytes','page_bytes'):
            value[f'pre_run_{kind}_{key}']=counts.get(key)
    value['ksm_policy']=row.get('ksm',row.get('ksm_policy'))
    value['image_digest']=row.get('image',{}).get('digest')
    value['workload_config']=json.dumps(row.get('workloads',[]),sort_keys=True,separators=(',',':'))
    observations=row.get('observations',[])
    for key in ('total_host_pfn_bytes','file_cache_pfn_bytes','idax_native_body_pfn_bytes','idax_native_index_pfn_bytes','ram_snapshot_backing_pfn_bytes'):
        values=[r[key] for r in observations if r.get(key) is not None];value[key]=max(values) if values else None
    timing=row.get('timing',{});elapsed=row.get('elapsed_ns',0)
    measured_elapsed=row.get('elapsed_excluding_observer_ns',elapsed)
    cpu=[t['result'].get('guest_tool_cpu_s') for t in row.get('tools',[]) if not t.get('cache_hit')]
    value.update(tool_wall_s=timing.get('tool_wall_ns',0)/1e9,lifecycle_s=timing.get('lifecycle_ns',0)/1e9,
                 host_total_cpu_s=row['host_total_cpu']['usage_usec']/1e6 if (row.get('host_total_cpu') or {}).get('usage_usec') is not None else None,
                 memory_gib_seconds=row.get('memory_gib_seconds'),memory_peak_bytes=row.get('memory_peak_bytes'),
                 elapsed_s=elapsed/1e9,elapsed_excluding_observer_s=measured_elapsed/1e9,
                 monitor_pause_s=timing.get('monitor_pause_ns',0)/1e9,think_time_s=timing.get('think_time_ns',0)/1e9,
                 guest_tool_cpu_s=sum(cpu) if cpu and None not in cpu else None,
                 lifecycle_fraction=timing.get('lifecycle_ns',0)/timing['accounted_ns'] if timing.get('accounted_ns') else None,
                 rollout_throughput_per_hour=row.get('completed_rollouts',0)*3600e9/elapsed if elapsed else None,
                 throughput_excluding_observer_per_hour=row.get('completed_rollouts',0)*3600e9/measured_elapsed if measured_elapsed else None)
    latencies=[t['result']['tool_wall_ns']/1e9 for t in row.get('tools',[]) if t.get('result',{}).get('tool_wall_ns') is not None and not t.get('cache_hit') and not t.get('replay_for_restore')]
    value['tool_samples']=len(latencies)
    value['p99_tool_latency_s']=statistics_of(latencies)['p99'] if len(latencies)>=100 else None
    if row.get('trace_version')==2:
        value.update({k:row.get(k) for k in ('run_id','campaign_id','campaign_identity','events_sha256','build_id','host_id','config_id',
            'source_split','cache_enabled','cache_control_id','feedback_policy','strict_equivalent',
            'tool_check','planned_tools','returned_tools',
            'replay_equivalent','infra_status','expected_rollouts','completed_rollouts',
            'verified_rollouts','successful_rollouts','verify','cold','major_faults','guest_kernel_release',
            'body_direct_io','durable_flush','receipt_error',*A_DEFAULTS)})
        if row.get('source_split')=='live_llm':
            run=verification_run(row,index)
            value.update(verification_run_id=run,
                         verification_source='missing' if not run else 'inline' if row['verify'] else 'separate')
            if not row.get('verified_rollouts'):value['successful_rollouts']=None
        if 'events' in row:
            value['normalized_tool_count']=sum(bool(e.get('normalized_fields')) for e in row['events'])
            if row.get('tool_check') == 'execution':
                value['changed_status_count']=sum(e.get('execution_match') is False for e in row['events'])
        value['requested_wait_s']=timing['wait_requested_ns']/1e9 if 'wait_requested_ns' in timing else None
        for name, volume in row.get('storage', {}).items():
            for key in ('device', 'filesystem'):
                value[name+'_'+key]=volume[key]
        value.update({k:row.get('io_delta',{}).get(k) for k in ('rbytes','wbytes')})
        value.update({k:row.get('effective',{}).get(k) for k in
                      ('envd','vmm_direct','vmm_cache','ksm','damon','free_page_reporting','lower_direct_io','upper_direct_io')})
        for key in GUEST_LIMITS:
            observed = {guest.get(key) for guest in row.get('guest_capabilities', [])}
            value[key] = next(iter(observed)) if len(observed) == 1 else None
        value['think_time_s']=timing['wait_actual_ns']/1e9 if 'wait_actual_ns' in timing else None
        value['lifecycle_s']=timing['lifecycle_ns']/1e9 if 'lifecycle_ns' in timing else None
        value['tool_wall_s']=timing['tool_wall_ns']/1e9 if 'tool_wall_ns' in timing else None
        if 'elapsed_ns' not in row:
            for k in ('tool_wall_s','elapsed_s','elapsed_excluding_observer_s','monitor_pause_s'):
                value[k]=None
    return value


def bounded_write(path,text):
    if len(text.encode())>=LIMIT:raise ValueError('paper artifact exceeds strict 1 MiB bound: '+str(path))
    Path(path).write_text(text)


def write_csv_parts(path,rows):
    keys=sorted({k for r in rows for k in r}) or ['status'];parts=[]
    stream=io.StringIO();writer=csv.DictWriter(stream,fieldnames=keys)
    writer.writeheader();header=stream.getvalue();header_size=len(header.encode())
    chunk=[header];size=header_size
    for row in rows:
        stream.seek(0);stream.truncate();writer.writerow(row)
        line=stream.getvalue();length=len(line.encode())
        if length+header_size>=LIMIT:raise ValueError('one paper CSV row exceeds 1 MiB')
        if size+length>=LIMIT:
            parts.append(''.join(chunk));chunk=[header];size=header_size
        chunk.append(line);size+=length
    parts.append(''.join(chunk))
    paths=[]
    for i,text in enumerate(parts):
        dest=path if len(parts)==1 else path.with_name(path.stem+f'.part-{i+1:03}'+path.suffix)
        bounded_write(dest,text);paths.append(dest.name)
    return paths


SERIES_KEYS=('host_id','build_id','config_id','source_split','campaign_identity','events_sha256',
             'verify','cold','cache_enabled','cache_control_id','memory_cap_gib','backend','workload','rollout',
             'memory_mib','branch_type','monitor_profile','think_time','workload_config',
             'ksm_policy','noisy_siblings','terminal_sample_policy',*A_DEFAULTS)


def series_key(row):
    return tuple(row.get(k) for k in SERIES_KEYS)


def figure_rows(name,records,index=None):
    if index is None:index=verification_index(records)
    rows=[]
    for raw in records:
        if raw.get('status')!='PASS':continue
        if name in ('fig1_macro_memory','fig2_macro_latency_cpu','fig3_rollout_modes','fig5_multigen_compaction'):
            if raw.get('backend') not in MAIN_BACKENDS:continue
        if raw.get('trace_version')==2:
            if raw.get('source_split')!='live_llm' or not eligible(raw,index) or raw.get('monitor_profile')=='off':continue
            physical=name in ('fig1_macro_memory','fig5_multigen_compaction')
            if physical != (raw.get('monitor_profile') in ('calibrated','audit')):continue
        flat=flattened(raw,index)
        if name=='fig7_ksm_isolation':
            rows.extend(dict(flat,**r) for r in raw.get('convergence',[]))
            rows.extend(dict(flat,normal_tool_latency_s=r['latency_s'],probability=r['probability'],
                             noisy_siblings=raw['isolation']['noisy_siblings']) for r in raw.get('isolation',{}).get('cdf',[]))
        elif name=='fig8_sensitivity':
            if raw.get('parameter'):rows.append(flat)
        elif name=='fig4_density_pareto':
            if raw.get('experiment')=='density' and raw.get('concurrency'):rows.append(flat)
        elif name=='fig6_ablation':
            if not raw.get('experiment') and raw.get('backend') in ('idax-static-base','idax-no-zeroed','idax-no-handoff','idax-full-suffix','idax-full'):rows.append(flat)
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
                groups[series_key(row)].append(row)
        for group in groups.values():
            ordered=sorted(row['normal_tool_latency_s'] for row in group)
            ranks={v:(i+1)/len(ordered) for i,v in enumerate(ordered)}
            for row in group:row['probability']=ranks[row['normal_tool_latency_s']]
    return rows


def aggregate_rows(rows):
    groups=defaultdict(list)
    keys=SERIES_KEYS+('parameter','parameter_value','concurrency')
    for row in rows:
        groups[tuple(row.get(k) for k in keys)].append(row)
    result=[]
    for key,values in groups.items():
        numeric={k for row in values for k,v in row.items() if type(v) in (int,float) and k not in keys and k!='round'}
        for metric in sorted(numeric):
            stats=statistics_of([v.get(metric) for v in values])
            if values[0].get('campaign_identity') and stats['n']<100:stats['p99']=None
            result.append(dict(zip(keys,key),metric=metric,**stats))
    return result


def plot_figure(name,rows,output):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from run_evaluation_matrix import percentile
    series={}
    def label(row):
        key=series_key(row)
        if key not in series:
            fields=('backend','workload','rollout','think_time','monitor_profile','ksm_policy',
                    'noisy_siblings','terminal_sample_policy')
            parts=[str(row[k]) for k in fields if row.get(k) is not None]
            for field in ('campaign_id','source_split','host_id','build_id','cache_enabled','cache_control_id','memory_cap_gib','cold','verify',*A_DEFAULTS):
                if row.get(field) is not None:
                    value=str(row[field])
                    parts.append(field+'='+(value[:10] if field in ('host_id','build_id','cache_control_id') else value))
            # Keep the campaign and host details without stretching a single
            # legend entry across the adjoining measurement panels.
            series[key]=textwrap.fill(f'[{len(series)+1}] ' + ' / '.join(parts),
                                      width=52,break_on_hyphens=False)
        return series[key]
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
    legend_height=0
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
        # Each campaign keeps the same position across panels, even if a metric is missing.
        handles={}
        if name!='fig5_multigen_compaction':
            for row in rows:
                if any(row.get(metric) is not None for metric in metrics):
                    label(row)
        for axis,metric in zip(axes[0],metrics):
            if name=='fig5_multigen_compaction':
                trend(axis,rows,'generation',metric);continue
            groups=defaultdict(list)
            for row in rows:
                if row.get(metric) is not None:groups[label(row)].append(row[metric])
            if not groups:empty(axis)
            for i,key in enumerate(series.values()):
                if key not in groups:continue
                values=groups[key]
                stats=statistics_of(values)
                handles[key]=axis.errorbar(i+1,stats['median'],color=f'C{i%10}',
                    yerr=[[stats['median']-stats['min']],[stats['max']-stats['median']]],fmt='o',label=key)
            if groups:axis.set_xticks(range(1,len(series)+1))
            axis.set_title(metric,fontsize=10);axis.grid(alpha=.2)
        if handles:
            names=list(series.values())
            legend=figure.legend([handles[k] for k in names],names,fontsize=6,loc='lower center',
                                 ncol=min(len(names),len(metrics)),frameon=False)
            legend_height=legend.get_window_extent(figure.canvas.get_renderer()).height/figure.dpi+.2
            figure.set_figheight(figure.get_figheight()+legend_height)
    figure.tight_layout(rect=(0,legend_height/figure.get_figheight(),1,1))
    for suffix in ('svg','pdf'):
        path=output/(name+'.'+suffix);figure.savefig(path)
        if path.stat().st_size>=LIMIT:raise ValueError('vector artifact exceeds 1 MiB: '+str(path))
    plt.close(figure)


def export(records,output,*,audit=False,inventory=None):
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    report=audit_records(records,inventory);files=[]
    index=verification_index(records)
    # Even a failed audit produces a reviewable report and retains failed attempts.
    files.extend(write_csv_parts(output/'measurements.csv',[flattened(r,index) for r in records]))
    pairs=paired_rows(records,index)
    files.extend(write_csv_parts(output/'paired.csv',pairs))
    files.extend(write_csv_parts(output/'audit.csv',report['failures']))
    accepted=[flattened(r,index) for r in records if r.get('backend') in MAIN_BACKENDS and
              (eligible(r,index) if r.get('trace_version')==2 else r.get('status')=='PASS')]
    files.extend(write_csv_parts(output/'statistics.csv',aggregate_rows(accepted)))
    if inventory and inventory.get('density'):files.extend(write_csv_parts(output/'density-summary.csv',inventory['density']))
    manifest=dict(status=report['status'] if audit else 'UNAUDITED',records=len(records),failed_samples=sum(r.get('status')!='PASS' for r in records),figures={})
    for name in FIGURES:
        rows=figure_rows(name,records,index);files.extend(write_csv_parts(output/(name+'.csv'),rows))
        plot_figure(name,rows,output);manifest['figures'][name]=dict(rows=len(rows),status='OBSERVED' if rows else 'NO_DATA')
    manifest['tables']=files
    bounded_write(output/'summary.json',json.dumps(manifest,indent=2)+'\n')
    bounded_write(output/'summary.md',f"Paper export: {manifest['status']}\n\nRaw attempts: {len(records)}; failed attempts retained: {manifest['failed_samples']}.\n\n"+
        '\n'.join(f"- {name}: {row['status']} ({row['rows']} rows)" for name,row in manifest['figures'].items())+'\n')
    return dict(manifest=manifest,audit=report)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results',type=Path,required=True);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--audit',action='store_true')
    parser.add_argument('--verification-results',type=Path,help='Separate light --verify matrix for live timing runs')
    args=parser.parse_args(argv)
    try:records,inventory=collect_records(args.results,args.verification_results)
    except ValueError as exc:parser.error(str(exc))
    value=export(records,args.output,audit=args.audit,inventory=inventory)
    print('status='+value['manifest']['status']);return 1 if args.audit and value['audit']['status']!='PASS' else 0


if __name__=='__main__':raise SystemExit(main())
