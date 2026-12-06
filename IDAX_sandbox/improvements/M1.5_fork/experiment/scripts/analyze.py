#!/usr/bin/env python3
"""Export per-child intervals and a critical-child stage breakdown, without hashes."""
import argparse
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[4]
STAGES={
    'child_storage_broker_ms':['child_storage_broker'],
    'child_fc_launch_fd_ms':['child_fc_launch','child_bind_sources'],
    'child_load_window_ms':['child_load_snapshot','child_restore_windows'],
    'child_resume_vsock_thaw_ms':['child_resume_vsock_thaw'],
    'child_envd_ready_ms':['child_envd_ready'],
}


def analyze(directory):
    pointer=json.loads((directory/'p4-lab.json').read_text())
    run=ROOT/pointer['run']
    full=json.loads((run/'result.json').read_text())
    rows=[]
    for sample in full['runs']:
        raw=run/f"r{sample['round']}-{sample['mode']}"
        events=[json.loads(line) for line in (raw/'fork-timeline.jsonl').read_text().splitlines()]
        for fork in sample['fork_intervals']:
            begin,end=fork['start_ns'],fork['end_ns']
            selected=[r for r in events if begin<=r['start_ns']<=r['end_ns']<=end]
            def duration(work, names):
                return sum(r['end_ns']-r['start_ns'] for r in selected if r['work']==work and r['event'] in names)/1e6
            children=[]
            for index,work in enumerate(fork['children']):
                spans=[r for r in selected if r['work']==work]
                assert all(any(r['event']==name for r in spans) for name in
                           ('child_storage_broker','child_fc_launch','child_load_snapshot','child_resume_vsock_thaw','child_envd_ready'))
                stage_events={event for names in STAGES.values() for event in names}
                ordered=sorted((r for r in spans if r['event'] in stage_events),key=lambda r:r['start_ns'])
                assert all(a['end_ns']<=b['start_ns'] for a,b in zip(ordered,ordered[1:])), 'overlapping stage accounting'
                children.append(dict(child=index+1,work=work,
                    start_ms=(min(r['start_ns'] for r in spans)-begin)/1e6,
                    end_ms=(max(r['end_ns'] for r in spans)-begin)/1e6,
                    stages={name:duration(work,names) for name,names in STAGES.items()},
                    intervals=[dict(event=r['event'],start_ms=(r['start_ns']-begin)/1e6,
                        end_ms=(r['end_ns']-begin)/1e6,
                        **{k:v for k,v in r.items() if k not in ('event','start_ns','end_ns','work','pid')}) for r in spans]))
            critical=max(children,key=lambda r:r['end_ms'])
            stages=dict(capture_ms=duration(fork['parent_work'],['capture']),
                parent_resume_thaw_ms=duration(fork['parent_work'],['parent_resume_thaw']),**critical['stages'])
            total=(end-begin)/1e6
            stages['other_ms']=total-sum(stages.values())
            row=dict(mode=sample['mode'],round=sample['round'],generation=fork['generation'],
                total_ms=total,critical_child=critical['child'],stages=stages,children=children,
                parent_intervals=[dict(event=r['event'],start_ms=(r['start_ns']-begin)/1e6,
                    end_ms=(r['end_ns']-begin)/1e6,
                    **{k:v for k,v in r.items() if k not in ('event','start_ns','end_ns','work','pid')})
                    for r in selected if r['work']==fork['parent_work']])
            rows.append(row)
    output=directory/'fork-stages.json'
    output.write_text(json.dumps(dict(clock='CLOCK_MONOTONIC',
        aggregation='Stage durations of the last child to finish; concurrent children are never summed.',
        source_run=str(run.relative_to(ROOT)),forks=rows),indent=2)+'\n')
    lines=['| Mode | R | Fork | Total | Capture | Parent | Storage | Launch + FD | Load + windows | Resume + thaw | Envd | Other |',
           '| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in rows:
        values=[row['total_ms'],*row['stages'].values()]
        lines.append(f"| {row['mode']} | {row['round']} | {row['generation']} | "+' | '.join(f'{v:.3f}' for v in values)+' |')
    (directory/'fork-stages.md').write_text('\n'.join(lines)+'\n')
    print('\n'.join(lines))
    plot(rows,directory/'fork-waterfall.svg')
    return rows


def plot(rows,path):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch
    labels=['capture','parent_resume_thaw','child_storage_broker','child_fc_launch',
        'child_load_snapshot','child_bind_sources','child_restore_windows','child_resume_vsock_thaw','child_envd_ready']
    colors=dict(zip(labels,plt.get_cmap('tab10').colors))
    fig,axes=plt.subplots(len(rows),1,figsize=(12,2.3*len(rows)),squeeze=False,layout='constrained')
    for ax,row in zip(axes.flat,rows):
        for lane,spans in [(0,row['parent_intervals'])]+[(c['child'],c['intervals']) for c in row['children']]:
            for span in spans:
                if span['event'] in colors:
                    ax.barh(lane,span['end_ms']-span['start_ms'],left=span['start_ms'],height=.65,color=colors[span['event']])
        ax.set_title(f"{row['mode']} R{row['round']} {row['generation']} — {row['total_ms']:.1f} ms")
        ax.set_yticks(range(4),['parent','child 1','child 2','child 3']);ax.invert_yaxis()
        ax.set_xlim(0,max(r['total_ms'] for r in rows)*1.01);ax.set_xlabel('ms since fork request (CLOCK_MONOTONIC)')
        ax.grid(axis='x',alpha=.2)
    fig.legend(handles=[Patch(color=colors[k],label=k) for k in labels],loc='outside lower center',ncol=3,fontsize=8)
    fig.savefig(path)
    plt.close(fig)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    analyze(parser.parse_args().directory)
