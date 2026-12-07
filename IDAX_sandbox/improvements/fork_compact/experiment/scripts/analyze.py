#!/usr/bin/env python3
"""Export measured values; never replace a failed cell with successful siblings."""
import csv
import json
import argparse
import tarfile
from pathlib import Path
from statistics import median
from artifacts import load_report

EXPERIMENT=Path(__file__).resolve().parents[1]
RESULTS=EXPERIMENT/'results'
MIB=1<<20


def write_csv(name,rows):
    if not rows:return
    fields=list(dict.fromkeys(k for r in rows for k in r))
    with (EXPERIMENT/name).open('w') as stream:
        writer=csv.DictWriter(stream,fields);writer.writeheader();writer.writerows(rows)


def report(cell):
    return load_report(cell)


def clean(run):
    return not any(run.get('cleanup',{}).values()) and run.get('cgroup_removed',False)


def command_cpu(cell, run):
    """Preserve every action, including pre-fork CPU outliers."""
    roots=list((RESULTS/cell).glob('runs/lab-*/'+run['raw_directory']))
    assert len(roots)==1,(cell,run['raw_directory'])
    rows=[]
    for archive in sorted(roots[0].glob('*/results.tar')):
        with tarfile.open(archive) as stream:
            for member in sorted(stream.getmembers(),key=lambda m:m.name):
                if not member.isfile() or not member.name.endswith('/result.json'):continue
                result=json.load(stream.extractfile(member))
                for action in result['actions']:
                    rows.append(dict(cell=cell,round=run['round'],variant=run['variant'],
                        branch=result['branch'],segment=result['segment'],step=action['step'],
                        cpu_seconds=action['cpu_seconds'],wall_seconds=action['wall_ns']/1e9,
                        exit_code=action['exit_code']))
    assert abs(sum(r['cpu_seconds'] for r in rows)-run['tool_cpu_seconds'])<1e-6,cell
    return rows


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-figures',action='store_true',help='lightweight progress export while a different cell runs')
    args=parser.parse_args()
    f1=[];captures=[];f2=[];f3=[];density=[];status=[];gc_steps=[];sphinx_cpu=[]
    for cell in ('f1-xarray','f1-sphinx','f1-sphinx-repeat','f1-prettier','f1-late','f2-final','f3','f4-final','handoff-density'):
        data=report(cell)
        if data is None:continue
        status.append(dict(cell=cell,passed=data['passed'],runs=len(data['runs']),
            excluded_prefixes=data.get('excluded_prefixes',[]),host=data.get('host',{})))
        for run in data['runs']:
            common=dict(cell=cell,round=run['round'],variant=run.get('variant',run.get('batch','')),
                report_passed=data['passed'],run_passed=run['passed'],cleanup_zero=clean(run))
            raw=run.get('raw_directory','results/runs/'+Path(data['run']).name+f"/r{run['round']}-{common['variant']}")
            traces=list((RESULTS/cell).glob('runs/lab-*/'+raw+'/native-gc.jsonl'))
            if traces:
                steps=[json.loads(line) for line in traces[0].read_text().splitlines()]
                assert all(r['scanned_entries']<=64 and r['examined']<=64 and not r['errors'] for r in steps),traces[0]
                gc_steps.append(dict(common,steps=len(steps),max_scan=max(r['scanned_entries'] for r in steps),
                    median_ms=median(r['elapsed_ns'] for r in steps)/1e6,
                    max_ms=max(r['elapsed_ns'] for r in steps)/1e6,
                    total_ms=sum(r['elapsed_ns'] for r in steps)/1e6,
                    reclaimed_mib=sum(r['reclaimed_disk_blocks_bytes'] for r in steps)/MIB,
                    already_removed=sum(r.get('already_removed',0) for r in steps),errors=0))
            if cell.startswith('f1-'):
                if cell.startswith('f1-sphinx'):sphinx_cpu.extend(command_cpu(cell,run))
                row=dict(common,task=data['task'],early_fork_ms=run['fork_ns'][0]/1e6,
                    late_fork_ms=run['fork_ns'][1]/1e6,
                    snapshot_ms=run.get('snapshot_ns',0)/1e6 if 'snapshot_ns' in run else '',
                    pfn_mib=run['physical_union_bytes']/MIB,file_cache_mib=run['file_cache_union_bytes']/MIB,
                    cgroup_peak_mib=run['cgroup_memory_peak_bytes']/MIB,
                    tool_cpu_s=run['tool_cpu_seconds'],tool_wall_s=run['tool_wall_seconds'],
                    memory_integral_gib_s=run['cgroup_memory_integral_gib_s'],
                    body_direct_io=all(o['body_io_fds'] and all(fd['direct'] for fd in o['body_io_fds'])
                        for o in run['observations']),raw_directory=run['raw_directory'])
                f1.append(row)
                paths=list((RESULTS/cell).glob('runs/lab-*/'+run['raw_directory']+'/fork-timeline.jsonl'))
                timeline=[json.loads(line) for line in paths[0].read_text().splitlines()] if paths else []
                for capture in run['capture_timings']:
                    sub=dict(common,task=data['task'],operation=capture['operation'])
                    sub.update({k:v for k,v in capture.items() if isinstance(v,(int,float))})
                    sub.update({'ram_export_'+k:v for k,v in capture.get('ram_export',{}).items()
                        if isinstance(v,(int,float))})
                    idax=capture.get('idax') or {}
                    sub.update({k:v for k,v in idax.items() if isinstance(v,(int,float))})
                    before=idax.get('native_before_freeze',{})
                    after=idax.get('native_after_freeze',{})
                    sub.update({'freeze_native_'+k:after[k]-v for k,v in before.items()
                        if isinstance(v,(int,float)) and k in after})
                    for interval in run['fork_intervals']:
                        if interval['generation']+'-fork'!=capture['operation']:continue
                        sub['fork_wall_ns']=interval['end_ns']-interval['start_ns']
                        for event in ('child_storage_broker','broker_clone_bundle','broker_native_init','broker_native_ready',
                                      'broker_process_start','child_start_resume','child_envd_ready'):
                            durations=[t.get('native_ready_ns',t['end_ns']-t['start_ns']) for t in timeline if t['event']==event
                                and t.get('work') in interval['children']]
                            if durations:sub[event+'_max_ns']=max(durations)
                    captures.append(sub)
            elif cell in ('f2-final','f4-final'):
                for generation in run['generations']:
                    comp=generation['compaction'] or {}
                    settled=next(o for o in run['observations'] if o['stage']==f"g{generation['generation']}-retired")
                    f2.append(dict(common,generation=generation['generation'],
                        native_disk_mib=generation['native_disk']['allocated_bytes']/MIB,
                        total_disk_mib=generation['total_disk']['total_allocated_bytes']/MIB,
                        retired_pfn_mib=generation['retired_pfn_bytes']/MIB,
                        retired_body_pfn_mib=settled['source_body_cache_bytes']/MIB,
                        retired_index_pfn_mib=settled['source_index_cache_bytes']/MIB,
                        retired_ram_backing_pfn_mib=sum(f['resident_bytes'] for f in settled['files'] if f['kind']=='ram')/MIB,
                        retired_file_cache_mib=settled['file_cache_union_bytes']/MIB,
                        ready_pfn_mib=generation['ready_pfn_bytes']/MIB,
                        live_sources=generation['live_sources'],live_nodes=generation['live_nodes'],
                        fork_ms=generation['fork_ns']/1e6,capture_ms=generation['capture_ns']/1e6,
                        compact_ms=comp.get('elapsed_ns',0)/1e6,
                        compact_copied_mib=comp.get('copied_bytes',0)/MIB,
                        compact_reason=comp.get('plan',{}).get('reason',''),
                        gc_reclaimed_mib=generation['gc_reclaimed_bytes']/MIB,
                        gc_removed_link_mib=generation['gc_removed_bytes']/MIB,
                        gc_passes=generation['gc_passes'],shared_pages=generation['sharing']['shared_pages'],
                        gc_step_median_ms=generation.get('gc_step_median_ns',0)/1e6,
                        gc_step_max_ms=generation.get('gc_step_max_ns',0)/1e6,
                        gc_live_root_hits=generation.get('gc_live_root_hits',0),
                        pages=generation['sharing']['pages'],
                        pinned_retired_bindings=len(generation['drain'].get('pinned_retired_bindings',[]))))
            elif cell=='f3':
                comp=run['compaction']
                f3.append(dict(common,hot_duplicate_mib=run['hot_duplicate_bytes']/MIB,
                    copied_mib=comp['copied_bytes']/MIB,live_mib=comp['live_bytes']/MIB,
                    compact_ms=comp['elapsed_ns']/1e6,capture_ms=run['capture']['capture_ns']/1e6,
                    old_new_hot_shared_pages=sum(h['shared_with_old_pages'] for h in run['hot_layers']),
                    new_hot_shared_pages=sum(h['new_children']['shared_pages'] for h in run['hot_layers']),
                    coexist_pfn_mib=run['coexist_pfn_bytes']/MIB,
                    after_exit_pfn_mib=run['after_old_exit_pfn_bytes']/MIB,
                    coexist_native_disk_mib=run['disk_with_old_sibling']['allocated_bytes']/MIB,
                    after_exit_native_disk_mib=run['disk_after_old_exit']['allocated_bytes']/MIB))
            else:
                assert len(run['captures'])==1,(cell,run['workload'])
                capture=run['captures'][0];detail=capture['idax']
                density.append(dict(common,workload=run['workload'],fork_ms=run['fork_ns']/1e6,**run['payload'],
                    capture_ms=capture['capture_ns']/1e6,prepare_ms=capture['prepare_ns']/1e6,
                    save_ms=capture['save_ns']/1e6,handoff_ms=detail['handoff_ns']/1e6,
                    ranges_vsock_ms=detail['ranges_vsock_ns']/1e6,ranges_calls=detail['ranges_calls'],
                    rows=detail['range_rows'],prepare_source_calls=detail['prepare_source_calls'],
                    prepare_source_ms=detail['prepare_source_rpc_ns']/1e6,
                    installed_pages=detail['installed_pages']))
    write_csv('f1-runs.csv',f1);write_csv('f1-captures.csv',captures)
    write_csv('f2-generations.csv',f2);write_csv('f3-runs.csv',f3);write_csv('handoff-density.csv',density)
    write_csv('native-gc-steps.csv',gc_steps)
    write_csv('sphinx-command-cpu.csv',sphinx_cpu)
    medians=[];comparisons=[]
    for cell in sorted({r['cell'] for r in f1}):
        groups={variant:[r for r in f1 if r['cell']==cell and r['variant']==variant]
            for variant in ('overlaybd','m1.5','fork_compact')}
        for key in ('early_fork_ms','late_fork_ms','snapshot_ms','pfn_mib','file_cache_mib',
                    'cgroup_peak_mib','tool_cpu_s','tool_wall_s','memory_integral_gib_s'):
            values={variant:median(r[key] for r in rows) for variant,rows in groups.items()
                if rows and all(isinstance(r[key],(int,float)) for r in rows)}
            for variant,value in values.items():
                medians.append(dict(cell=cell,variant=variant,metric=key,median=value,n=len(groups[variant])))
            if 'fork_compact' in values:
                comparisons.append(dict(cell=cell,metric=key,**values,
                    vs_m15_pct=(values['fork_compact']/values['m1.5']-1)*100,
                    vs_overlaybd_pct=(values['fork_compact']/values['overlaybd']-1)*100))
    write_csv('f1-medians.csv',medians);write_csv('f1-comparison.csv',comparisons)
    lines=['# F1 每轮原始值与中位数','',
        '每个单元格依次为 R1 / R2 / 中位数。原始两轮与补充复测分别列出，不丢弃离群值。','',
        '| Cell | 指标 | OverlayBD | M1.5 开关消融 | fork_compact | vs 消融 | vs OverlayBD |',
        '| --- | --- | ---: | ---: | ---: | ---: | ---: |']
    for comparison in comparisons:
        cell= comparison['cell'];metric=comparison['metric'];values=[]
        for variant in ('overlaybd','m1.5','fork_compact'):
            rows=sorted([r for r in f1 if r['cell']==cell and r['variant']==variant],key=lambda r:r['round'])
            values.append(' / '.join(f'{r[metric]:.2f}' for r in rows)+f" / **{comparison[variant]:.2f}**")
        lines.append('| '+' | '.join([cell,metric,*values,f"{comparison['vs_m15_pct']:+.2f}%",
                                     f"{comparison['vs_overlaybd_pct']:+.2f}%"] )+' |')
    (EXPERIMENT/'f1-rounds.md').write_text('\n'.join(lines)+'\n')
    (EXPERIMENT/'validation-summary.json').write_text(json.dumps(status,indent=2)+'\n')
    if not args.no_figures:figures(f1,f2,f3)
    print(json.dumps(dict(cells=status,f1_comparisons=comparisons),indent=2))


def figures(f1,f2,f3):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({'font.size':10,'svg.hashsalt':'fork_compact','axes.spines.top':False,
                         'axes.spines.right':False})
    if f1:
        cells=sorted({r['cell'] for r in f1 if r['cell'] in ('f1-xarray','f1-sphinx','f1-prettier')})
        fig,axes=plt.subplots(1,3,figsize=(12,3.6))
        for ax,metric,title in zip(axes,('early_fork_ms','snapshot_ms','pfn_mib'),
                                  ('Early fork (ms)','Snapshot (ms)','Physical PFN union (MiB)')):
            for n,variant in enumerate(('overlaybd','m1.5','fork_compact')):
                values=[[r[metric] for r in f1 if r['cell']==c and r['variant']==variant] for c in cells]
                x=[i+(n-1)*.24 for i in range(len(cells))]
                ax.bar(x,[median(v) for v in values],width=.23,label=variant)
                for xx,ys in zip(x,values):ax.scatter([xx]*len(ys),ys,color='black',s=10,zorder=3)
            ax.set_xticks(range(len(cells)),[c.removeprefix('f1-') for c in cells]);ax.set_title(title)
        axes[0].legend(frameon=False,fontsize=8);fig.tight_layout()
        fig.savefig(EXPERIMENT/'f1-fork.svg',metadata={'Date':None});plt.close(fig)
    values=[r for r in f2 if r['cell']=='f2-final']
    if values:
        fig,axes=plt.subplots(2,2,figsize=(11,7));axes=axes.ravel()
        for ax,metric,title in zip(axes,('native_disk_mib','retired_body_pfn_mib','retired_pfn_mib','live_sources'),
                                  ('Native allocated disk (MiB)','Rootfs body PFNs (MiB)',
                                   'Whole group + backing PFNs (MiB)','Live body sources')):
            for variant in ('off','gc','compact'):
                rows=[r for r in values if r['variant']==variant]
                if not rows:continue
                xs=sorted({r['generation'] for r in rows})
                ys=[[r[metric] for r in rows if r['generation']==g] for g in xs]
                line=ax.plot(xs,[median(y) for y in ys],marker='o',markersize=3,label=variant)[0]
                ax.fill_between(xs,[min(y) for y in ys],[max(y) for y in ys],alpha=.15,color=line.get_color())
            ax.set_title(title);ax.set_xlabel('Generation');ax.set_xticks([1,4,8,12])
        axes[0].legend(frameon=False);fig.tight_layout()
        fig.savefig(EXPERIMENT/'f2-convergence.svg',metadata={'Date':None});plt.close(fig)
    if f3:
        fig,axes=plt.subplots(1,3,figsize=(10,3.6))
        variants=('selective','full-suffix')
        for ax,metric,title in zip(axes,('hot_duplicate_mib','copied_mib','compact_ms'),
                                  ('Extra hot PFNs (MiB)','Copied body (MiB)','Compaction (ms)')):
            rows=[[r[metric] for r in f3 if r['variant']==v] for v in variants]
            ax.bar(variants,[median(r) for r in rows],color=['#2c7fb8','#fdae61'])
            for n,ys in enumerate(rows):ax.scatter([n]*len(ys),ys,color='black',s=15,zorder=3)
            ax.set_title(title)
        fig.tight_layout();fig.savefig(EXPERIMENT/'f3-tradeoff.svg',metadata={'Date':None});plt.close(fig)


if __name__=='__main__':main()
