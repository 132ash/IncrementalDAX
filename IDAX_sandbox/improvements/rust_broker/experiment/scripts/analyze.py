#!/usr/bin/env python3
"""Export complete measurements, including failed gates and positive deltas."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median

EXPERIMENT=Path(__file__).resolve().parents[1]
RESULTS=EXPERIMENT/'results'
MIB=1<<20
B1=('b1-xarray','b1-sphinx','b1-prettier','b1-late')
EVENTS=('child_storage_broker','broker_process_start','broker_clone_bundle','broker_native_init',
        'broker_native_ready','child_start_resume','child_envd_ready','child_fc_launch',
        'child_resume_vsock_thaw','broker_vsock_connect')


def load(cell,phase='p4'):
    path=RESULTS/cell/(phase+'-lab.json')
    if not path.exists():return None
    value=json.loads(path.read_text())
    if 'detail_report' in value:return json.loads((path.parent/value['detail_report']).read_text())
    return value


def raw(cell,run,filename):
    paths=list((RESULTS/cell).glob('runs/lab-*/'+run['raw_directory']+'/'+filename))
    assert len(paths)==1,(cell,run['raw_directory'],filename,paths)
    return paths[0]


def timeline(cell,run):
    return [json.loads(line) for line in raw(cell,run,'fork-timeline.jsonl').read_text().splitlines()]


def event_ns(row):
    return row.get('native_init_ns',row.get('native_ready_ns',row['end_ns']-row['start_ns']))


def durations(trace,children):
    values={}
    for event in EVENTS:
        times=[event_ns(t) for t in trace if t['event']==event and t['work'] in children]
        if times:
            values[event+'_max_ns']=max(times)
            values[event+'_median_ns']=median(times)
    return values


def clean(run):
    return bool(run.get('cgroup_removed')) and not any(run.get('cleanup',{}).values())


def direct(run):
    return bool(run.get('observations')) and all(o['body_io_fds'] and all(f['direct'] for f in o['body_io_fds']) for o in run['observations'])


def write_csv(name,rows):
    if not rows:return
    with (EXPERIMENT/name).open('w') as stream:
        fields=list(dict.fromkeys(key for row in rows for key in row))
        writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader();writer.writerows(rows)


def compact_reports():
    """Keep unmodified full JSON under ignored runs, with lossless references."""
    for path in RESULTS.glob('*/p*-lab.json'):
        if path.stat().st_size<1<<20:continue
        value=json.loads(path.read_text());assert 'detail_report' not in value
        labs=list(path.parent.glob('runs/lab-*'));assert len(labs)==1
        target=labs[0]/(path.stem+'-full.json')
        if target.exists():assert target.read_bytes()==path.read_bytes()
        else:target.write_bytes(path.read_bytes())
        value['detail_report']=str(target.relative_to(path.parent))
        for row in value.get('runs',[]):
            keys=[k for k in ('observations','capture_timings','fork_intervals') if k in row]
            row['detail_field_counts']={k:len(row[k]) for k in keys}
            for key in keys:del row[key]
        payload=json.dumps(value,indent=2)+'\n';assert len(payload.encode())<1<<20,path
        path.write_text(payload)


def export(figures=True):
    runs=[];captures=[];b2=[];generations=[];selective=[];gc=[];checks=[];reconnects=[];tool_segments=[]
    for cell in B1:
        report=load(cell)
        if report is None:continue
        checks.append(dict(cell=cell,passed=report['passed'],runs=len(report['runs']),equivalence=report.get('equivalence'),excluded_prefixes=report.get('excluded_prefixes',[])))
        for run in report['runs']:
            shared=dict(cell=cell,round=run['round'],variant=run['variant'])
            row=dict(shared,task=report['task'],start_ms=run['start_ns']/1e6,early_fork_ms=run['fork_ns'][0]/1e6,
                late_fork_ms=run['fork_ns'][1]/1e6,snapshot_ms=run['snapshot_ns']/1e6 if 'snapshot_ns' in run else '',
                pfn_mib=run['physical_union_bytes']/MIB,file_cache_mib=run['file_cache_union_bytes']/MIB,
                cgroup_peak_mib=run['cgroup_memory_peak_bytes']/MIB,memory_integral_gib_s=run['cgroup_memory_integral_gib_s'],
                tool_cpu_s=run['tool_cpu_seconds'],tool_wall_s=run['tool_wall_seconds'],passed=run['passed'],
                cleanup_zero=clean(run),body_direct_io=direct(run),raw_directory=run['raw_directory'],
                max_python_brokers=max(len(o.get('python_broker_processes',[])) for o in run['observations']))
            assert row['cleanup_zero'] and row['body_direct_io'] and row['passed'],shared
            assert run['variant']!='rust_broker' or row['max_python_brokers']==0,shared
            runs.append(row)
            for action in run['actions']:
                tool_segments.append(dict(shared,branch=action['branch'],segment=action['segment'],
                    cpu_s=action['cpu_seconds'],wall_s=action['wall_ns']/1e9))
            trace=timeline(cell,run)
            for capture in run['capture_timings']:
                sub=dict(shared,operation=capture['operation'])
                sub.update({k:v for k,v in capture.items() if isinstance(v,(int,float))})
                sub.update({'ram_export_'+k:v for k,v in capture.get('ram_export',{}).items() if isinstance(v,(int,float))})
                idax=capture.get('idax') or {}
                sub.update({k:v for k,v in idax.items() if isinstance(v,(int,float))})
                before=idax.get('native_before_freeze',{});after=idax.get('native_after_freeze',{})
                sub.update({'freeze_native_'+k:after[k]-v for k,v in before.items() if isinstance(v,(int,float)) and k in after})
                for interval in run['fork_intervals']:
                    if interval['generation']+'-fork'==capture['operation']:
                        sub['fork_wall_ns']=interval['end_ns']-interval['start_ns']
                        sub.update(durations(trace,interval['children']))
                        for t in trace:
                            if t['event']=='broker_vsock_connect' and t['work'] in interval['children']:
                                reconnects.append(dict(shared,operation=capture['operation'],work=t['work'],
                                    elapsed_ms=(t['end_ns']-t['start_ns'])/1e6,attempts=t['attempts'],policy=t['policy'],
                                    failures=json.dumps(t.get('failures',[]),separators=(',',':'))))
                captures.append(sub)
            trace_path=raw(cell,run,'native-gc.jsonl') if run['variant']!='overlaybd' else None
            if trace_path:
                steps=[json.loads(line) for line in trace_path.read_text().splitlines()]
                assert all(not r['errors'] and r['scanned_entries']<=64 and r['examined']<=64 for r in steps)
                gc.append(dict(shared,steps=len(steps),errors=0,median_ms=median(r['elapsed_ns'] for r in steps)/1e6,
                    max_ms=max(r['elapsed_ns'] for r in steps)/1e6,total_ms=sum(r['elapsed_ns'] for r in steps)/1e6))
    for cell in ('phase1-prefix','b2'):
        report=load(cell)
        if report is None:continue
        checks.append(dict(cell=cell,passed=report['passed'],runs=len(report['runs'])))
        for run in report['runs']:
            trace=timeline(cell,run)
            children={t['work'] for t in trace if t['event']=='child_storage_broker'}
            row=dict(cell=cell,round=run['round'],variant=run['variant'],start_ms=run['start_ns']/1e6,
                fork_ms=run['fork_ns'][0]/1e6,passed=run['passed'],cleanup_zero=clean(run),body_direct_io=direct(run),
                raw_directory=run['raw_directory'],**durations(trace,children))
            row.update({k:v for k,v in run['capture_timings'][0].items() if isinstance(v,(int,float))})
            b2.append(row)
    report=load('b3-generations')
    if report:
        checks.append(dict(cell='b3-generations',passed=report['passed'],runs=len(report['runs'])))
        for run in report['runs']:
            assert clean(run) and direct(run)
            assert all('python_broker_processes' in o and not o['python_broker_processes'] for o in run['observations'])
            for generation in run['generations']:
                assert generation['sharing']['shared_pages']==generation['sharing']['pages']==4096
                assert not generation['drain'].get('pinned_retired_bindings'),generation['generation']
                settled=next(o for o in run['observations'] if o['stage']==f"g{generation['generation']}-retired")
                comp=generation['compaction'] or {}
                generations.append(dict(round=run['round'],generation=generation['generation'],
                    native_disk_mib=generation['native_disk']['allocated_bytes']/MIB,
                    body_pfn_mib=settled['source_body_cache_bytes']/MIB,index_pfn_mib=settled['source_index_cache_bytes']/MIB,
                    pfn_mib=generation['retired_pfn_bytes']/MIB,file_cache_mib=settled['file_cache_union_bytes']/MIB,
                    fork_ms=generation['fork_ns']/1e6,capture_ms=generation['capture_ns']/1e6,
                    live_sources=generation['live_sources'],live_nodes=generation['live_nodes'],
                    copied_mib=comp.get('copied_bytes',0)/MIB,compact_ms=comp.get('elapsed_ns',0)/1e6,
                    shared_pages=generation['sharing']['shared_pages'],pages=generation['sharing']['pages'],
                    pinned_retired_bindings=len(generation['drain'].get('pinned_retired_bindings',[])),
                    gc_step_median_ms=generation.get('gc_step_median_ns',0)/1e6,gc_step_max_ms=generation.get('gc_step_max_ns',0)/1e6,
                    passed=run['passed'],cleanup_zero=clean(run),body_direct_io=direct(run)))
    report=load('b3-selective')
    if report:
        checks.append(dict(cell='b3-selective',passed=report['passed'],runs=len(report['runs'])))
        for run in report['runs']:
            assert clean(run) and direct(run)
            assert all('python_broker_processes' in o and not o['python_broker_processes'] for o in run['observations'])
            selective.append(dict(round=run['round'],variant=run['variant'],passed=run['passed'],cleanup_zero=clean(run),
                body_direct_io=direct(run),hot_duplicate_mib=run['hot_duplicate_bytes']/MIB,
                copied_mib=run['compaction']['copied_bytes']/MIB,capture_ms=run['capture']['capture_ns']/1e6,
                old_new_hot_shared_pages=sum(h['shared_with_old_pages'] for h in run['hot_layers']),
                new_hot_shared_pages=sum(h['new_children']['shared_pages'] for h in run['hot_layers'])))
    medians=[];comparisons=[]
    metrics=('start_ms','early_fork_ms','late_fork_ms','snapshot_ms','pfn_mib','file_cache_mib','cgroup_peak_mib','memory_integral_gib_s','tool_cpu_s','tool_wall_s')
    for cell in B1:
        for metric in metrics:
            values={}
            for variant in ('overlaybd','python_broker','rust_broker'):
                samples=[r[metric] for r in runs if r['cell']==cell and r['variant']==variant and isinstance(r[metric],(int,float))]
                if samples:
                    values[variant]=median(samples)
                    medians.append(dict(cell=cell,variant=variant,metric=metric,n=len(samples),median=median(samples),minimum=min(samples),maximum=max(samples)))
            if 'rust_broker' in values and 'python_broker' in values:
                comparisons.append(dict(cell=cell,metric=metric,**values,vs_python_pct=(values['rust_broker']/values['python_broker']-1)*100,
                    vs_overlaybd_pct=(values['rust_broker']/values['overlaybd']-1)*100 if 'overlaybd' in values else '',
                    non_regression=values['rust_broker']<=values['python_broker']))
    write_csv('b1-runs.csv',runs);write_csv('b1-captures.csv',captures);write_csv('b1-medians.csv',medians);write_csv('b1-comparison.csv',comparisons)
    write_csv('b1-reconnects.csv',reconnects)
    write_csv('b1-tools.csv',tool_segments)
    write_csv('b2-ablation.csv',[r for r in b2 if r['cell']=='b2']);write_csv('phase1-ablation.csv',[r for r in b2 if r['cell']=='phase1-prefix'])
    write_csv('b3-generations.csv',generations);write_csv('b3-selective.csv',selective);write_csv('native-gc-steps.csv',gc)
    historical=EXPERIMENT.parents[1]/'fork_compact/experiment/f2-generations.csv'
    b3_comparison=[]
    if generations and historical.exists():
        old=[r for r in csv.DictReader(historical.open()) if r['cell']=='f2-final' and r['variant']=='compact']
        for generation in range(1,13):
            for new_key,old_key in [('native_disk_mib','native_disk_mib'),('body_pfn_mib','retired_body_pfn_mib'),
                                    ('fork_ms','fork_ms'),('gc_step_median_ms','gc_step_median_ms')]:
                before=median(float(r[old_key]) for r in old if int(r['generation'])==generation)
                after=median(r[new_key] for r in generations if r['generation']==generation)
                b3_comparison.append(dict(generation=generation,metric=new_key,python_historical=before,rust=after,
                    delta_pct=(after/before-1)*100 if before else '',comparison='historical fork_compact F2; not a same-binary fresh A/B'))
    write_csv('b3-comparison.csv',b3_comparison)
    suites=[]
    for cell,phase in [('phase1-p2-ready','p2'),('phase1-p3','p3'),('combined-p2','p2'),('combined-p3','p3'),
                       ('combined-compact-final','p4'),('separate-compact','p4'),('p2-final','p2'),('p3-final','p3'),
                       ('p3-audit','p3'),('combined-compact-audit','p4'),('separate-compact-audit','p4')]:
        data=load(cell,phase)
        if data:suites.append(dict(cell=cell,passed=data['passed'],cleanup=data.get('cleanup'),run=data['run'],
            cases=[dict(case=r.get('case'),passed=r['passed'],cleanup=r.get('cleanup')) for r in data.get('runs',[])]))
    hosts=[]
    for path in sorted(RESULTS.glob('*/benchmark-host.json')):
        record=json.loads(path.read_text())
        hosts.append(dict(cell=path.parent.name,restored=record.get('restored'),requested_khz=record['requested_khz'],ksm_during=record['ksm_during'],cpus=record['cpus']))
    expected=set(B1)|{'b2','b3-generations','b3-selective'}
    final_suites={'combined-compact-final','separate-compact','p2-final','p3-final','p3-audit','combined-compact-audit','separate-compact-audit'}
    complete=(expected.issubset({r['cell'] for r in checks}) and final_suites.issubset({r['cell'] for r in suites})
        and len(runs)==24 and len(generations)==24 and all(r['passed'] for r in checks+suites))
    validation=dict(complete=complete,suites=suites,cells=checks,hosts=hosts,
        b1_runs=len(runs),b3_generation_samples=len(generations),
        exact_median_regressions=[r for r in comparisons if not r['non_regression']],
        b3_historical_increases=[r for r in b3_comparison if r['rust']>r['python_historical']],
        zero_regression_measured=bool(comparisons) and all(r['non_regression'] for r in comparisons),
        previous_failures=[dict(cell='phase1-p2',reason='Local registry was stopped before sandbox creation; restarted the existing container.'),
            dict(cell='combined-compact',reason='C3 exposed GC registration outliving TempDir after async Drop; fixed by shutdown quiescence and avoiding deferred cleanup after successful stop.')],
        note='Every positive median delta is retained; two rounds do not establish statistical equivalence.')
    (EXPERIMENT/'validation-final.json').write_text(json.dumps(validation,indent=2)+'\n')
    if figures and runs:plot(runs,captures,generations)
    return validation


def plot(runs,captures,generations):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({'font.size':9,'svg.hashsalt':'idax-rust-broker','axes.spines.top':False,'axes.spines.right':False})
    cells=[c for c in B1[:3] if any(r['cell']==c for r in runs)]
    variants=('overlaybd','python_broker','rust_broker')
    fig,axes=plt.subplots(1,3,figsize=(12,3.6))
    for ax,metric,title in zip(axes,('early_fork_ms','late_fork_ms','child_storage_broker_max_ns'),('Early fork (ms)','Late fork (ms)','Early child storage max (ms)')):
        for n,variant in enumerate(variants):
            samples=[]
            for cell in cells:
                if metric.endswith('_ns'):samples.append([r[metric]/1e6 for r in captures if r['cell']==cell and r['variant']==variant and r['operation']=='early-fork' and metric in r])
                else:samples.append([r[metric] for r in runs if r['cell']==cell and r['variant']==variant])
            xs=[i+(n-1)*.25 for i in range(len(cells))]
            ax.bar(xs,[median(v) if v else 0 for v in samples],width=.24,label=variant)
            for x,ys in zip(xs,samples):ax.scatter([x]*len(ys),ys,c='black',s=8,zorder=3)
        ax.set_xticks(range(len(cells)),[c.removeprefix('b1-') for c in cells]);ax.set_title(title)
    axes[0].legend(frameon=False,fontsize=7);fig.tight_layout();fig.savefig(EXPERIMENT/'b1-fork.svg',metadata={'Date':None});plt.close(fig)
    fig,axes=plt.subplots(1,2,figsize=(9,3.6))
    for ax,metric,title in zip(axes,('pfn_mib','cgroup_peak_mib'),('Physical PFN union (MiB)','Cgroup memory peak (MiB)')):
        for n,variant in enumerate(variants):
            samples=[[r[metric] for r in runs if r['cell']==cell and r['variant']==variant] for cell in cells]
            xs=[i+(n-1)*.25 for i in range(len(cells))]
            ax.bar(xs,[median(v) if v else 0 for v in samples],width=.24,label=variant)
            for x,ys in zip(xs,samples):ax.scatter([x]*len(ys),ys,c='black',s=8,zorder=3)
        ax.set_xticks(range(len(cells)),[c.removeprefix('b1-') for c in cells]);ax.set_title(title)
    axes[0].legend(frameon=False,fontsize=7);fig.tight_layout();fig.savefig(EXPERIMENT/'b1-memory.svg',metadata={'Date':None});plt.close(fig)
    if generations:
        historical=list(csv.DictReader((EXPERIMENT/'b3-comparison.csv').open())) if (EXPERIMENT/'b3-comparison.csv').exists() else []
        fig,axes=plt.subplots(1,3,figsize=(12,3.6))
        for ax,metric,title in zip(axes,('native_disk_mib','body_pfn_mib','fork_ms'),
                ('Native allocated (MiB)','Source body PFN (MiB)','Fork latency (ms)')):
            for number in (1,2):
                samples=[r for r in generations if r['round']==number]
                ax.plot([r['generation'] for r in samples],[r[metric] for r in samples],marker='.',label=f'Rust R{number}')
            samples=[r for r in historical if r['metric']==metric]
            if samples:ax.plot([int(r['generation']) for r in samples],[float(r['python_historical']) for r in samples],
                linestyle='--',color='gray',label='Historical Python median')
            ax.set_xlabel('Generation');ax.set_xticks((1,4,8,12));ax.set_title(title)
        axes[0].legend(frameon=False,fontsize=7);fig.tight_layout();fig.savefig(EXPERIMENT/'b3-convergence.svg',metadata={'Date':None});plt.close(fig)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-figures',action='store_true');parser.add_argument('--compact',action='store_true')
    args=parser.parse_args()
    if args.compact:compact_reports()
    result=export(not args.no_figures)
    print(json.dumps({k:v for k,v in result.items() if k not in ('suites','cells','hosts','exact_median_regressions')},indent=2))
