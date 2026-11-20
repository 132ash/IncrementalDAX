#!/usr/bin/env python3
"""Validate paired E1-E4 samples and summarize timings and memory in JSON."""
import argparse
import json
from pathlib import Path
from statistics import median


def load(path):
    return json.loads(path.read_text())


def distribution(values):
    return dict(values=values,median=median(values),minimum=min(values),maximum=max(values))


def timings(rows, select):
    return distribution([select(row)/1e6 for row in rows])


def paired(rows, first, second, select):
    a={r['pair']:r for r in rows if r['mode']==first}
    b={r['pair']:r for r in rows if r['mode']==second}
    assert set(a)==set(b)=={1,2,3},(first,second,a.keys(),b.keys())
    return distribution([select(a[n])/select(b[n]) for n in (1,2,3)])


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('e1','e2','e3','e4','output'): p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    report={}
    for stage in ('e1','e2','e3','e4'):
        directory=getattr(args,stage)
        config=load(directory/'config.json')
        rows=load(directory/'samples.json')
        assert not config['tracing'] and config['rounds']==3,config
        fragments=config['fragments'] if stage=='e3' else [None]
        assert len(rows)==3*len(config['modes'])*len(fragments),(stage,len(rows))
        for cleanup in directory.glob('*cleanup.json'):
            value=load(cleanup)
            assert value['runtime_removed'] and not value.get('errors'),(cleanup,value)
        for residue in directory.glob('*-exit.json'):
            value=load(residue)
            assert not value['qemu_pids_alive'] and not value['devices_remaining'] and value['runtime_removed'],(residue,value)
        for row in rows:
            for stopped in row['stopped']:
                if 'mapping' in stopped:
                    assert all(stopped['mapping'][key]==0 for key in ('ranges','range_bytes','source_bytes')),stopped
        result=dict(configuration=config,modes={})
        for mode in config['modes']:
            selected=sorted((r for r in rows if r['mode']==mode),key=lambda r:r['pair'])
            target={}
            if stage=='e1':
                for n in (0,1):
                    phases=[r['rounds'][n] for r in selected]
                    target[str(phases[0]['modified_bytes'])]=dict(
                        write_ms=timings(phases,lambda r:r['write']['write_ns']),
                        first_ms=timings(phases,lambda r:r['first']['elapsed_ns']),
                        repeat_ms=timings(phases,lambda r:r['repeat']['elapsed_ns']),
                        pause_ms=timings(phases,lambda r:r['checkpoint']['pause_ns']),
                        cycle_ms=timings(phases,lambda r:r['checkpoint_revisit_ns']),
                        hot_gate=[r['first']['elapsed_ns']<=r['repeat']['elapsed_ns']*1.25+2e6 for r in phases],
                        guest_minor_faults=[r['first']['minor_faults'] for r in phases],
                        breakdown_ms={name:timings(phases,select) for name,select in {
                            'freeze':lambda r:r['checkpoint']['freeze_ns'],
                            'seal_publish':lambda r:r['checkpoint']['backend_ns'],
                            **{key:lambda r,k=key:r['checkpoint']['handoff'].get(k,0) for key in
                                ('layout_ns','resolve_ns','bind_ns','prefault_ns','install_ns','work_ns','overlap_ns')},
                            'thaw':lambda r:r['checkpoint']['thaw_guest_ns']}.items()})
            elif stage=='e2':
                target=dict(first_ms=timings(selected,lambda r:r['restores'][0]['first']['elapsed_ns']),
                    repeat_ms=timings(selected,lambda r:r['restores'][0]['repeat']['elapsed_ns']),
                    restore_first_ms=timings(selected,lambda r:r['restores'][0]['restore_first_ns']),
                    save_restore_first_ms=timings(selected,lambda r:r['save_restore_first_ns']),
                    save_ms=timings(selected,lambda r:r['memory']['save_ns']),
                    snapshot_bytes=distribution([r['memory']['snapshot_bytes'] for r in selected]),
                    hot_record_bytes=distribution([r['memory']['hot_record_bytes'] for r in selected]),
                    hot_gate=[r['restores'][0]['first']['elapsed_ns']<=
                        r['restores'][0]['repeat']['elapsed_ns']*1.25+2e6 for r in selected],
                    breakdown_ms={key:timings(selected,lambda r,k=key:r['restores'][0]['restore'][k])
                        for key in ('binding_ns','load_ns','prefault_ns','total_ns')})
            elif stage=='e3':
                for fragment in fragments:
                    subset=[r for r in selected if r['fragment']==fragment]
                    target[fragment]=dict(total_ms=timings(subset,lambda r:r['total_ns']),
                        first_ms=timings(subset,lambda r:r['first']['elapsed_ns']),
                        repeat_ms=timings(subset,lambda r:r['repeat']['elapsed_ns']),
                        setup_ms=timings(subset,lambda r:r['initial']['elapsed_ns']),
                        cache_growth_bytes=distribution([r['additional_cache_bytes'] for r in subset]),
                        guest_minor_faults=[r['first']['minor_faults'] for r in subset])
            else:
                target['points']={name:distribution([next(p for p in r['points'] if p['name']==name)['memory_bytes']
                    for r in selected]) for name in ('shared','one-percent','g1','g4','g8')}
                target['g8_minus_g4_per_vm_bytes']=distribution([
                    (r['points'][-1]['memory_bytes']-r['points'][-2]['memory_bytes'])/2 for r in selected])
                if mode.startswith('n1'):
                    target['metadata_bytes']={point:distribution([
                        sum(c['guest']['file'][key] for key in ('range_bytes','xarray_bytes'))+
                        c['guest']['device']['source_bytes']
                        for r in selected for c in next(v for v in r['points'] if v['name']==point)['counters']])
                        for point in ('shared','one-percent','g1','g4','g8')}
            result['modes'][mode]=target
        comparisons={}
        for mode in ('n1-4k','n1'):
            if mode not in config['modes']: continue
            for baseline in ('n0','n1-4k','overlaybd'):
                if baseline not in config['modes'] or baseline==mode: continue
                metrics={}
                if stage=='e1':
                    for n,size in enumerate(('4MiB','256MiB')):
                        metrics[size+'-cycle']=paired(rows,mode,baseline,lambda r:r['rounds'][n]['checkpoint_revisit_ns'])
                        metrics[size+'-pause']=paired(rows,mode,baseline,lambda r:r['rounds'][n]['checkpoint']['pause_ns'])
                elif stage=='e2':
                    metrics['restore_first']=paired(rows,mode,baseline,lambda r:r['restores'][0]['restore_first_ns'])
                elif stage=='e3':
                    for fragment in fragments:
                        subset=[r for r in rows if r['fragment']==fragment]
                        metrics[fragment]=paired(subset,mode,baseline,lambda r:r['total_ns'])
                else:
                    for n,name in enumerate(('shared','one-percent','g1','g4','g8')):
                        metrics[name]=paired(rows,mode,baseline,lambda r:r['points'][n]['memory_bytes'])
                comparisons[mode+'/'+baseline]=metrics
        n0={r['pair']:r for r in rows if r['mode']=='n0'}
        n1=sorted((r for r in rows if r['mode']=='n1'),key=lambda r:r['pair'])
        gates={}
        if stage=='e1':
            for n,size in enumerate(('4MiB','256MiB')):
                current=[r['rounds'][n] for r in n1]
                base=[n0[r['pair']]['rounds'][n] for r in n1]
                gates[size]=dict(
                    pause=[a['checkpoint']['pause_ns']<=b['checkpoint']['pause_ns']+max(2e6,b['checkpoint']['pause_ns']*.05)
                           for a,b in zip(current,base)],
                    cycle=[a['checkpoint_revisit_ns']<=b['checkpoint_revisit_ns']*.8 for a,b in zip(current,base)])
        elif stage=='e2':
            gates['restore_first']=[r['restores'][0]['restore_first_ns']<=n0[r['pair']]['restores'][0]['restore_first_ns']*.8 for r in n1]
            gates['shared_and_isolated']=[r['pfns']['equal_pfn_bytes']>=256<<20 and r['pfns']['different_pfn_bytes']==0 and r['isolation'] for r in n1]
        elif stage=='e3':
            for fragment,limit in (('mapping-cold',.5),('body-cold',.9)):
                base={r['pair']:r for r in rows if r['mode']=='n0' and r['fragment']==fragment}
                gates[fragment]=[r['total_ns']<=base[r['pair']]['total_ns']*limit for r in n1 if r['fragment']==fragment]
            sparse=[r for r in n1 if r['fragment']=='sparse']
            gates['sparse_extra_cache']=[r['additional_cache_bytes']-(16<<20)<=max(2<<20,(16<<20)*.25) for r in sparse]
            gates['queue_peak']=[r['counters']['qemu']['peak']<=16<<20 for r in n1]
        else:
            gates['g8_minus_g4']=[(r['points'][-1]['memory_bytes']-r['points'][-2]['memory_bytes'])/2<=1<<20 for r in n1]
            gates['metadata']=[all(sum(c['guest']['file'][key] for key in ('range_bytes','xarray_bytes'))+
                c['guest']['device']['source_bytes']<=4<<20 for p in r['points'] for c in p['counters']) for r in n1]
            gates['resident_budget']=[all(a['memory_bytes']<=b['memory_bytes']+2*max(4<<20,(1<<30)*.01)
                for a,b in zip(r['points'],n0[r['pair']]['points'])) for r in n1]
        result['gates']=gates
        result['paired_ratios']=comparisons
        report[stage]=result
    args.output.write_text(json.dumps(report,indent=2)+'\n')


if __name__=='__main__': main()
