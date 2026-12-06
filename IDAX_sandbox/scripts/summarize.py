#!/usr/bin/env python3
"""Summarize measured runs; never substitute estimates for absent samples."""
import json
from pathlib import Path
import re
import shutil
import statistics
import tarfile
import argparse

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results-dir',type=Path,default=ROOT/'results')
    results=parser.parse_args().results_dir
    pointer=json.loads((results/'p4-lab.json').read_text())
    run=ROOT/pointer['run'];full=json.loads((run/'result.json').read_text())
    assert full['passed'] and len(full['runs'])==4,'P4 has not completed'
    compact={k:v for k,v in pointer.items() if k!='runs'};compact['runs']=[]
    tests=[]
    for row in full['runs']:
        result={k:v for k,v in row.items() if k not in ('actions','observations','capture_timings')}
        captures=sorted(row['capture_timings'],key=lambda r:r['path'])
        assert len(captures)==3,'expected early fork, snapshot, late fork capture'
        result['capture_timings']=captures
        result['observations']=[{k:v for k,v in r.items() if k not in ('files','processes','body_io_fds')} for r in row['observations']]
        result['body_direct_io_verified']=all(r['body_io_fds'] and all(fd['direct'] for fd in r['body_io_fds']) for r in row['observations'])
        result['actions']=len([a for s in row['actions'] for a in s['actions']])
        result['nonzero_exits']=[dict(segment=s['segment'],step=a['step'],exit_code=a['exit_code']) for s in row['actions'] for a in s['actions'] if a['exit_code']]
        compact['runs'].append(result)
        directory=run/f"r{row['round']}-{row['mode']}"
        for archive in sorted(directory.glob('*/results.tar')):
            with tarfile.open(archive) as stream:
                for member in stream.getmembers():
                    if not member.isfile() or not member.name.endswith(('.stdout','.stderr')):continue
                    text=stream.extractfile(member).read().decode(errors='replace')
                    for line in text.splitlines():
                        if re.search(r'\b\d+ (passed|failed|error|errors)\b',line):
                            tests.append(dict(mode=row['mode'],round=row['round'],branch=archive.parent.name,
                                log=member.name,summary=line.strip()))
    assert all(r['body_direct_io_verified'] for r in compact['runs'])
    groups={}
    for row in tests:
        group=groups.setdefault((row['mode'],row['round']),{})
        group.setdefault((row['branch'],row['log']),[]).append(
            re.findall(r'\b\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b',row['summary']))
    assert len(groups)==4 and all(value==groups[('overlaybd',1)] for value in groups.values()),'pytest counts differ'
    compact['pytest_count_vectors_equal']=True
    output=results/'task-output';output.mkdir(exist_ok=True)
    for patch in (run/'r1-overlaybd').glob('*/patch.diff'):
        shutil.copyfile(patch,output/(patch.parent.name+'.diff'))
    compact['raw_run']=str(run.relative_to(ROOT))
    (results/'p4-lab.json').write_text(json.dumps(compact,indent=2)+'\n')
    (results/'task-tests.json').write_text(json.dumps(tests,indent=2)+'\n')

    def metric(name):
        return lambda r:r[name]
    def capture(name):
        return lambda r:r['capture_timings'][1][name]
    def handoff(r):
        return (r['capture_timings'][1].get('idax') or {}).get('handoff_ns',0)
    metrics=[('冷启动 start (ms)',metric('start_ns'),1e6),('snapshot 总耗时 (ms)',metric('snapshot_ns'),1e6),
        ('snapshot：pause (ms)',capture('pause_ns'),1e6),('snapshot：准备（含冻结/切根/交接/report）(ms)',capture('prepare_ns'),1e6),
        ('snapshot：其中页交接 (ms)',handoff,1e6),('snapshot：save (ms)',capture('save_ns'),1e6),
        ('snapshot：GC（关闭）(ms)',lambda r:0,1),
        ('early fork 三子就绪 (ms)',lambda r:r['fork_ns'][0],1e6),('late fork 三子就绪 (ms)',lambda r:r['fork_ns'][1],1e6),
        ('总物理 PFN 并集，采样最大值 (MiB)',metric('physical_union_bytes'),1<<20),
        ('文件缓存 PFN 并集，采样最大值 (MiB)',metric('file_cache_union_bytes'),1<<20),
        ('cgroup memory.peak (MiB)',metric('cgroup_memory_peak_bytes'),1<<20),
        ('工具累计墙钟 (s)',metric('tool_wall_seconds'),1),('工具 CPU (s)',metric('tool_cpu_seconds'),1)]
    lines=['| 指标 | OverlayBD R1 / R2 / 中位数 | IDAX R1 / R2 / 中位数 | 中位数变化 |',
           '| --- | ---: | ---: | ---: |']
    summary=[]
    for name,get,scale in metrics:
        samples={mode:[get(r)/scale for r in sorted(compact['runs'],key=lambda r:r['round']) if r['mode']==mode] for mode in ('overlaybd','idax')}
        med={k:statistics.median(v) for k,v in samples.items()}
        delta=(med['idax']/med['overlaybd']-1)*100 if med['overlaybd'] and 'snapshot：准备' not in name else None
        display=[' / '.join(f'{n:.2f}' for n in [*samples[k],med[k]]) for k in ('overlaybd','idax')]
        lines.append(f'| {name} | {display[0]} | {display[1]} | '+(f'{delta:+.1f}%' if delta is not None else '—')+' |')
        summary.append(dict(metric=name,samples=samples,medians=med,change_percent=delta))
    (results/'comparison.json').write_text(json.dumps(summary,indent=2)+'\n')
    (results/'comparison.md').write_text('\n'.join(lines)+'\n')
    print('\n'.join(lines))

    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    fig,axes=plt.subplots(1,2,figsize=(11,4),layout='constrained')
    for ax,key,title in zip(axes,['physical_union_bytes','file_cache_union_bytes'],['Host PFN union','File-cache PFN union']):
        for row in compact['runs']:
            ax.plot(range(5),[r[key]/(1<<20) for r in row['observations']],
                color='#1874b5' if row['mode']=='overlaybd' else '#d76c16',
                linestyle='-' if row['round']==1 else '--',marker='o',label=f"{row['mode']} R{row['round']}")
        ax.set_title(title);ax.set_ylabel('MiB');ax.set_xticks(range(5),['prefix','early fork','early done','late fork','late done'],rotation=25)
        ax.set_ylim(bottom=0);ax.grid(alpha=.2);ax.legend(fontsize=8)
    fig.savefig(results/'memory-stages.svg')
    fig.savefig(ROOT/'build/memory-stages.png',dpi=120)


if __name__=='__main__':main()
