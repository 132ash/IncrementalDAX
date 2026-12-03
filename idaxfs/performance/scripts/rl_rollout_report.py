#!/usr/bin/env python3
"""Audit paired real rollout results, export timing/resource tables and plots."""
import argparse
import base64
import csv
import json
from pathlib import Path
from statistics import median

from agent_comparison_report import trend_metrics, memory_metrics

MIB = 1 << 20
TASKS = ['prettier-6604','sphinx-7590','xarray-6992']
STRATEGIES = ['grpo','bpo','tvcache-parallel']
ALL_STRATEGIES = [*STRATEGIES,'tvcache']
LABELS = {'grpo':'GRPO','bpo':'BPO','tvcache-parallel':'TVCache','tvcache':'TVCache sequential'}


def read(path):
    return json.loads(path.read_text())


def artifact(path):
    values = read(path)
    return {name:dict(value, bytes=base64.b64decode(value['bytes'])) if 'bytes' in value else value
            for name,value in values.items()}


def metrics(path, r):
    phases = {p['name']:p for p in r['phases']}
    start, end = r['start_ns'], r['end_ns']
    before, after = phases['execution-start'], phases['execution-complete']
    children = [c for g in r['restore_groups'] for c in g['children']]
    first = [next(a for a in sorted(r['actions'],key=lambda a:a['start_ns'])
                  if a['slot']==c['slot'] and a['start_ns']>=c['end_ns']) for c in children]
    out = dict(wall_s=(end-start)/1e9, roots_ready_s=(phases['roots-ready']['ns']-start)/1e9,
        root_fs_median_ms=median(s['startup_ns'] for s in r['starts'])/1e6,
        first_tool_complete_s=(min(a['end_ns'] for a in r['actions'])-start)/1e9,
        tools_sum_s=sum(a['host_ns'] for a in r['actions'])/1e9,
        backbone_tools_s=sum(a['host_ns'] for a in r['actions'] if a['role']=='backbone')/1e9,
        cpu_core_s=(after['cpu']['usage_usec']-before['cpu']['usage_usec'])/1e6,
        peak_mib=after['cgroup_peak_bytes']/MIB,
        pfn_mib=r['memory']['expanded_physical_union_bytes']/MIB,
        save_sum_ms=sum(s['save_ns'] for s in r['snapshots'])/1e6,
        checkpoint_sum_ms=sum(s['checkpoint_ns'] for s in r['snapshots'])/1e6,
        save_pause_sum_ms=sum(s['pause_ns'] for s in r['snapshots'])/1e6,
        restore_sum_ms=sum(g['wall_ns'] for g in r['restore_groups'])/1e6,
        restore_child_median_ms=median([c['ready_ns'] for c in children])/1e6 if children else 0,
        child_first_max_ms=max([a['host_ns'] for a in first],default=0)/1e6,
        child_prefault_max_ms=max([c['restore']['prefault_ns'] for c in children],default=0)/1e6,
        snapshot_sum_mib=sum(s['memory']['snapshot_bytes'] for s in r['snapshots'])/MIB,
        actions=len(r['actions']), segments=len(r['segments']), saves=len(r['snapshots']))
    out['save_restore_sum_ms'] = out['save_pause_sum_ms']+out['restore_sum_ms']
    if 'suffix-start' in phases:
        out['bpo_suffix_s'] = (end-phases['suffix-start']['ns'])/1e9
    out.update(trend_metrics(path,start,end))
    out.update(memory_metrics(r['memory']))
    return out


def audit(path, r):
    assert r['cold_body']['resident_bytes'] == 0, path
    if r['system']=='native':
        assert r['cold_manifest']['resident_bytes'] == 0, path
    count = r['expected']['leaves']
    assert count in (4, 7) and r['configuration'].get('rollout_count', 7) == count, path
    assert len(r['leaves']) == count and len(r['stopped']) == count, path
    qemus=[p for p in r['launches'] if p['role']=='qemu']
    assert len(qemus)==count, path
    for p in qemus:
        command=p['command']
        assert command[max(i for i,v in enumerate(command) if v=='-smp')+1]=='2', (path,command)
        assert command[max(i for i,v in enumerate(command) if v=='-m')+1]=='3072', (path,command)
    assert all(not s.get('memmap') or s['memmap']['registered_pages']==0 for s in r['stopped']), path
    assert all(not a['tool']['timeout'] for a in r['actions']), path
    assert len(r['actions'])==r['expected']['actions'] and len(r['segments'])==r['expected']['segments']
    for suffix,key,expected in [('cleanup','runtime_removed',True),('catalog-cleanup','open_artifact_fds',[])]:
        value=read(path.with_name(path.stem+'-'+suffix+'.json'))
        assert value[key]==expected and not value.get('errors'), (path,value)
    cgroup = read(path.with_name(path.stem+'-cgroup.json'))
    assert not cgroup['procs'].strip(), path
    events={k:int(v) for k,v in (line.split() for line in cgroup['events'].splitlines())}
    assert not any(events.get(k,0) for k in ['oom','oom_kill','max','high']), (path,events)
    assert all(g['files'] and all(f['direct'] for f in g['files']) for g in r['data_fds']), path
    for row in r['memory'].get('source_offset_comparison') or []:
        assert row['different_pfn_bytes']==0, path
    for group in r['restore_groups']:
        for child in group['children']:
            restore = child['restore']
            if r['system']=='native':
                assert restore['registration_validation']['covered'], path
                assert restore['prepared']['bytes']==sum(x['length'] for x in restore['prefault_ranges']), path
                assert restore['prepared']['ranges']==len(restore['prefault_ranges']), path
    return dict(path=str(path), cold=True, cleanup=True, pressure_events=events,
        source_pfn_comparisons=len(r['memory'].get('source_offset_comparison') or []),
        exit_mismatches=[dict(role=a['role'],segment=a['segment'],step=a['step'],
            expected=a['expected_exit'],actual=a['tool']['exit_code']) for a in r['actions'] if not a['expected_exit_matches']])


def table(headers, rows):
    return '\n'.join(['| '+' | '.join(headers)+' |', '| '+' | '.join(['---']*len(headers))+' |',
                      *['| '+' | '.join(map(str,row))+' |' for row in rows]])+'\n'


def write_csv(path, rows):
    fields=list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w') as stream:
        writer=csv.DictWriter(stream,fieldnames=fields)
        writer.writeheader();writer.writerows(rows)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input',type=Path,required=True)
    parser.add_argument('--parallel-input',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--allow-partial',action='store_true')
    args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    rows, records, audits, tools, cuts = [], {}, [], [], []
    for task in TASKS:
        for strategy in ALL_STRATEGIES:
            key=task+'-'+strategy
            for variant in ['r1','overlaybd']:
                base=args.parallel_input if strategy=='tvcache-parallel' and args.parallel_input else args.input
                path=base/key/'agent-replay'/f'agent-replay-1-{variant}.json'
                if not path.exists():
                    if args.allow_partial or strategy=='tvcache':continue
                    raise FileNotFoundError(path)
                r=read(path)
                audits.append(audit(path,r))
                records[(task,strategy,variant)] = (path,r)
                rows.append(dict(task=task,strategy=strategy,variant=variant,path=str(path),**metrics(path,r)))
                for a in r['actions']:
                    tools.append(dict(task=task,strategy=strategy,variant=variant,
                        **{k:a[k] for k in ['role','slot','segment','step','expected_exit','expected_exit_matches']},
                        ms=a['host_ns']/1e6,exit_code=a['tool']['exit_code'],guest_ms=a['tool']['elapsed_ns']/1e6,
                        user_ms=a['tool']['user_ns']/1e6,system_ms=a['tool']['system_ns']/1e6,
                        minor_faults=a['tool']['minor_faults'],major_faults=a['tool']['major_faults'],
                        input_blocks=a['tool']['input_blocks'],output_blocks=a['tool']['output_blocks'],
                        max_rss_kib=a['tool']['max_rss_kib'],
                        command=a['command']))
                for s in r['snapshots']:
                    g=next(g for g in r['restore_groups'] if g['snapshot']==s['name'])
                    cuts.append(dict(task=task,strategy=strategy,variant=variant,cut=s['name'],
                        save_ms=s['save_ns']/1e6,pause_ms=s['pause_ns']/1e6,
                        checkpoint_ms=s['checkpoint_ns']/1e6,restore_group_ms=g['wall_ns']/1e6,
                        contiguous_ready_ms=(g['end_ns']-s['start_ns'])/1e6 if strategy.startswith('tvcache') else '',
                        children=len(g['children']),source_owner=g['source_owner'],
                        snapshot_mib=s['memory']['snapshot_bytes']/MIB,
                        child_setup_max_ms=max(c['setup_ns'] for c in g['children'])/1e6,
                        child_load_max_ms=max(c['restore']['load_ns'] for c in g['children'])/1e6,
                        child_prefault_max_ms=max(c['restore']['prefault_ns'] for c in g['children'])/1e6,
                        shared_state_bytes=(g.get('shared_preparation') or {}).get('bytes',0)))
    paired, files, exit_differences = [], [], []
    for task in TASKS:
        reference = {}
        for strategy in ALL_STRATEGIES:
            pair = {r['variant']:r for r in rows if r['task']==task and r['strategy']==strategy}
            if set(pair)!={'r1','overlaybd'}:
                continue
            a,b=pair['r1'],pair['overlaybd']
            values={k:dict(idax=a[k],overlaybd=b[k],ratio=a[k]/b[k] if b[k] else None)
                    for k in a if isinstance(a[k],(int,float)) and k in b}
            paired.append(dict(task=task,strategy=strategy,values=values))
            pa,ra=records[(task,strategy,'r1')];pb,rb=records[(task,strategy,'overlaybd')]
            def action_map(r):return {(a['role'],a['segment'],a['step']):a for a in r['actions']}
            aa,bb=action_map(ra),action_map(rb)
            assert aa.keys()==bb.keys(),(pa,pb)
            for key in aa:
                assert aa[key]['command']==bb[key]['command']
                if aa[key]['tool']['exit_code']!=bb[key]['tool']['exit_code']:
                    exit_differences.append(dict(task=task,strategy=strategy,action=key,
                        idax=aa[key]['tool']['exit_code'],overlaybd=bb[key]['tool']['exit_code'],
                        stdout_equal=aa[key]['tool']['stdout']==bb[key]['tool']['stdout'],
                        stderr_equal=aa[key]['tool']['stderr']==bb[key]['tool']['stderr']))
            for role in ra['leaves']:
                av,bv=(artifact(p.with_name(r['leaves'][role]['artifact'])) for p,r in [(pa,ra),(pb,rb)])
                assert av==bv,(task,strategy,role,'cross-system artifact mismatch')
                if role in reference:
                    assert reference[role]==av,(task,strategy,role,'cross-policy artifact mismatch')
                else:reference[role]=av
                files.append(dict(task=task,strategy=strategy,role=role,files=len(av),
                    bytes=sum(len(v['bytes']) for v in av.values() if 'bytes' in v),
                    equal_systems=True,equal_policies=True))
    offline=[]
    for task in TASKS:
        stage=args.input/(task+'-grpo')/'agent-replay'
        if not (stage/'offline-preparation.json').exists():continue
        prep=read(stage/'offline-preparation.json')
        layout=read(stage/'base-manifest.json') if (stage/'base-manifest.json').exists() else read(stage/'manifest-summary.json')['measurements']
        offline.append(dict(task=task,batch=task+'-grpo',layout_s=layout['elapsed_ns']/1e9,
            compile_ms=prep['compile_ns']/1e6,verification_s=prep['verification']['elapsed_ns']/1e9,
            catalog_bytes=prep['bytes'],catalog_records=prep['records'],original_files=prep['verification']['records']))
    reference_pairs=[p for p in paired if p['strategy']=='tvcache']
    paired=[p for p in paired if p['strategy']!='tvcache']
    primary_rows=[r for r in rows if r['strategy']!='tvcache']
    primary_tools=[r for r in tools if r['strategy']!='tvcache']
    summary=dict(samples=len(rows),pairs=len(paired)+len(reference_pairs),actions=len(tools),
                 primary_samples=len(primary_rows),primary_pairs=len(paired),primary_actions=len(primary_tools),
                 rows=rows,pairs_data=paired,reference_pairs_data=reference_pairs,
                 audits=audits,artifacts=files,exit_differences=exit_differences,cuts=cuts,offline=offline)
    (args.output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    write_csv(args.output/'metrics.csv',primary_rows)
    write_csv(args.output/'tools.csv',primary_tools)
    write_csv(args.output/'checkpoints.csv',[r for r in cuts if r['strategy']!='tvcache'])
    write_csv(args.output/'reference-metrics.csv',[r for r in rows if r['strategy']=='tvcache'])
    write_csv(args.output/'reference-tools.csv',[r for r in tools if r['strategy']=='tvcache'])
    write_csv(args.output/'reference-checkpoints.csv',[r for r in cuts if r['strategy']=='tvcache'])
    def cell(p,key,places=3):
        v=p['values'][key]
        return f"{v['idax']:.{places}f} / {v['overlaybd']:.{places}f}"
    def change(p,key):return f"{100*(p['values'][key]['ratio']-1):+.1f}%"
    tables=[]
    tables.append(table(['任务','策略','任务墙钟 s（I/O）','变化','终态 PFN MiB（I/O）','变化','峰值 MiB（I/O）','GiB·s（I/O）'],
        [[p['task'],LABELS[p['strategy']],cell(p,'wall_s'),change(p,'wall_s'),cell(p,'pfn_mib'),change(p,'pfn_mib'),cell(p,'peak_mib'),cell(p,'cgroup_gib_seconds')] for p in paired]))
    for task in TASKS:
        selected=[p for p in paired if p['task']==task]
        if not selected:continue
        tables.append('\n'+task+'\n\n'+table(['指标']+[LABELS[p['strategy']]+'（I/O）' for p in selected],
            [[label]+[cell(p,key) if key in p['values'] else '—' for p in selected] for label,key in [
                ('启动到全部 root 任务环境 ready，s','roots_ready_s'),
                ('单 root 文件系统启动中位数，ms','root_fs_median_ms'),
                ('启动到首个工具完成，s','first_tool_complete_s'),('工具累计，s','tools_sum_s'),
                ('其中主干工具，s','backbone_tools_s'),
                ('完整保存累计，ms','save_sum_ms'),('保存暂停累计，ms','save_pause_sum_ms'),
                ('其中文件系统 checkpoint 累计，ms','checkpoint_sum_ms'),
                ('恢复组累计，ms','restore_sum_ms'),('保存暂停 + 恢复累计，ms','save_restore_sum_ms'),
                ('单 child ready 中位数，ms','restore_child_median_ms'),
                ('最慢 child prefault，ms','child_prefault_max_ms'),
                ('child 首工具最大值，ms','child_first_max_ms'),
                ('BPO 六后缀墙钟，s','bpo_suffix_s'),('任务墙钟，s','wall_s'),
                ('CPU，core-s','cpu_core_s'),('执行峰值，MiB','peak_mib'),
                ('执行积分，GiB·s','cgroup_gib_seconds'),('终态 PFN，MiB','pfn_mib'),
                ('RAM/device 快照合计，MiB','snapshot_sum_mib'),
                ('新增数据/索引层分配，MiB','layer_allocated_mib')]]))
    tables.append('\n内存分解\n\n'+table(['任务','策略','来源正文','来源索引','快照驻留','其他 backing','QEMU/后端剩余','控制器/辅助剩余','PFN 总量'],
        [[p['task'],LABELS[p['strategy']]]+[cell(p,key) for key in ['source_body_mib','source_index_mib','snapshots_mib','other_backing_mib','other_workers_mib','controller_auxiliary_mib','pfn_mib']] for p in paired]))
    cut_rows=[]
    for task in TASKS:
        for strategy in ['bpo','tvcache-parallel']:
            for cut in dict.fromkeys(c['cut'] for c in cuts if c['task']==task and c['strategy']==strategy):
                by_system={c['variant']:c for c in cuts if (c['task'],c['strategy'],c['cut'])==(task,strategy,cut)}
                if set(by_system)!={'r1','overlaybd'}:continue
                a,b=by_system['r1'],by_system['overlaybd']
                def cc(k):return f"{a[k]:.3f} / {b[k]:.3f}"
                cut_rows.append([task,LABELS[strategy],cut,a['children'],cc('save_ms'),cc('restore_group_ms'),
                    cc('contiguous_ready_ms') if strategy.startswith('tvcache') else '不连续',cc('child_prefault_max_ms'),cc('snapshot_mib')])
    tables.append('\n逐切点保存与恢复\n\n'+table(['任务','策略','切点','child 数','完整保存 ms','恢复组 ms','连续 ready ms','最大 prefault ms','快照 MiB'],cut_rows))
    (args.output/'tables.md').write_text('\n'.join(tables))
    if paired:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        import numpy as np
        labels=[p['task'].split('-')[0].capitalize()+' / '+LABELS[p['strategy']] for p in paired]
        fig,axes=plt.subplots(1,3,figsize=(13,6),sharey=True,layout='constrained')
        for ax,(key,title) in zip(axes,[('wall_s','Task wall time'),('peak_mib','Execution memory peak'),('cgroup_gib_seconds','Memory integral')]):
            values=[p['values'][key]['ratio'] for p in paired]
            ax.barh(np.arange(len(paired)),values,color=['#247a95' if v<=1 else '#bc7540' for v in values])
            ax.axvline(1,color='black',linewidth=.8)
            ax.set_title(title);ax.set_xlabel('IDAX R1 / OverlayBD')
            ax.set_xlim(0,max(1.12,max(values)*1.12))
            for i,v in enumerate(values):ax.text(v+.01,i,f'{v:.3f}',va='center',fontsize=8)
        axes[0].set_yticks(range(len(labels)),labels)
        axes[0].invert_yaxis()
        fig.suptitle('Seven frozen agent paths; one pair per workload and policy')
        for extension in ['svg','png']:
            fig.savefig(args.output/f'comparison.{extension}',dpi=180)
        plt.close(fig)
        fig,axes=plt.subplots(3,3,figsize=(13,9),layout='constrained')
        for i,task in enumerate(TASKS):
            for j,strategy in enumerate(STRATEGIES):
                ax=axes[i,j]
                for variant,color in [('r1','#247a95'),('overlaybd','#bc7540')]:
                    if (task,strategy,variant) not in records:continue
                    path,r=records[(task,strategy,variant)]
                    points=[json.loads(line) for line in path.with_name(path.stem+'-trend.jsonl').read_text().splitlines()]
                    points=sorted((p for p in points if r['start_ns']<=p['ns']<=r['end_ns']),key=lambda p:p['ns'])
                    ax.plot([(p['ns']-r['start_ns'])/1e9 for p in points],
                            [p['current']/MIB for p in points],color=color,
                            label='IDAX R1' if variant=='r1' else 'OverlayBD',linewidth=1.1)
                ax.set_title(task.split('-')[0].capitalize()+' / '+LABELS[strategy])
                ax.set_xlabel('Execution time (s)');ax.set_ylabel('Cgroup memory (MiB)')
                ax.set_ylim(bottom=0);ax.grid(alpha=.2)
        axes[0,0].legend()
        fig.suptitle('Natural execution timelines; terminal PFN observation excluded')
        for extension in ['svg','png']:
            fig.savefig(args.output/f'memory-timelines.{extension}',dpi=180)
        plt.close(fig)
    print(json.dumps(dict(samples=len(rows),primary_pairs=len(paired),reference_pairs=len(reference_pairs),
                         actions=len(tools),artifacts=len(files),exit_differences=exit_differences),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
