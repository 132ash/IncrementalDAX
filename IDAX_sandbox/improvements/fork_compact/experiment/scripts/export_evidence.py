#!/usr/bin/env python3
"""Recheck all recorded PFNs and publish small coordinate samples, without hashes."""
import csv
import json
from pathlib import Path

EXPERIMENT=Path(__file__).resolve().parents[1]
RESULTS=EXPERIMENT/'results'


def raw_run(cell,phase='p4'):
    report=json.loads((RESULTS/cell/(phase+'-lab.json')).read_text())
    assert report['passed'],cell
    name=Path(report['run']).name
    paths=list((RESULTS/cell).glob('runs/lab-*/results/runs/'+name))
    assert len(paths)==1,(cell,paths)
    return paths[0],report


def main():
    groups=[];samples=[]
    def group(label,files):
        files=sorted(files);assert files,label
        views=[json.loads(p.read_text()) for p in files]
        count=len(views[0]['pages']);assert all(len(v['pages'])==count for v in views)
        assert count and all(p['host_pfn']>0 for v in views for p in v['pages']),label
        shared=sum(len({v['pages'][i]['host_pfn'] for v in views})==1 for i in range(count))
        assert shared==count,(label,count,shared)
        assert all([p['offset'] for p in v['pages']]==[p['offset'] for p in views[0]['pages']] for v in views)
        positions=sorted({*range(min(4,count)),count//2,*range(max(0,count-4),count)})
        groups.append(dict(group=label,children=len(files),pages_per_child=count,shared_pages=shared,
            raw_files=[str(p.relative_to(EXPERIMENT)) for p in files],
            checked='all recorded PFNs/offsets; runtime complete_chain checked every 4096-byte page against expected bytes',
            sample_page_indices=positions))
        for vm,view in enumerate(views):
            for n in positions:
                page=view['pages'][n]
                samples.append(dict(group=label,vm=vm,**{k:page[k] for k in
                    ('offset','gpa','hva','host_pfn','source_device','source_inode','source_offset')}))
    p3,report=raw_run('p3-final','p3')
    group('P3-four-children',p3.glob('fork-chain-*.json'))
    group('P3-repository-restore',[p3/'repository-chain.json'])
    proof=json.loads((p3/'reuse-proof.json').read_text())
    reuse=dict(reused_pages=len(proof['reused']),raw_file=str((p3/'reuse-proof.json').relative_to(EXPERIMENT)),
        sampled_pages=proof['reused'][:4]+proof['reused'][-4:])
    compact,_=raw_run('p3-compact-final')
    for case in ('C1','C2'):
        group(case+'-compact-small',(compact/case).glob('new-compact-small-*.json'))
        group(case+'-new-big',(compact/case).glob('new-big-*.json'))
    group('C3-after-GUP-release',(compact/'C3').glob('after-unlock-small-*.json'))
    for cell in ('f2-final','f4-final'):
        if not (RESULTS/cell/'p4-lab.json').exists():continue
        root,_=raw_run(cell)
        for run in sorted(root.glob('r*-*')):
            for generation in range(1,13):group(cell+'/'+run.name+f'/g{generation}',run.glob(f'g{generation}-hot-*.json'))
    tradeoffs=[]
    if (RESULTS/'f3/p4-lab.json').exists():
        root,_=raw_run('f3')
        for run in sorted(root.glob('r*-*')):
            for n in range(2):
                group('f3/'+run.name+f'/hot{n}',run.glob(f'new-hot-{n}-*.json'))
                old=json.loads((run/f'old-hot-{n}-0.json').read_text())['pages']
                new=json.loads((run/f'new-hot-{n}-0.json').read_text())['pages']
                shared=sum(a['host_pfn']==b['host_pfn'] for a,b in zip(old,new))
                assert len(old)==len(new)==8192
                assert shared==(8192 if run.name.endswith('selective') else 0)
                tradeoffs.append(dict(run=run.name,hot_layer=n,pages=8192,old_new_shared_pages=shared))
    target=EXPERIMENT/'evidence';target.mkdir(exist_ok=True)
    with (target/'pfn-samples.csv').open('w') as stream:
        writer=csv.DictWriter(stream,list(samples[0]));writer.writeheader();writer.writerows(samples)
    (target/'index.json').write_text(json.dumps(dict(groups=groups,report_then_reuse=reuse,tradeoffs=tradeoffs),indent=2)+'\n')
    print(json.dumps(dict(groups=len(groups),sample_rows=len(samples),reused_pages=reuse['reused_pages'])))


if __name__=='__main__':main()
