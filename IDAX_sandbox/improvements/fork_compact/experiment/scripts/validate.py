#!/usr/bin/env python3
"""Validate raw evidence and cleanup, without replacing performance findings."""
import json
from pathlib import Path
from artifacts import load_report

EXPERIMENT=Path(__file__).resolve().parents[1]
RESULTS=EXPERIMENT/'results'
CELLS={'p3-final':('p3',None),'p3-compact-final':('p4',3),
       'f1-xarray':('p4',6),'f1-sphinx':('p4',6),'f1-prettier':('p4',6),
       'f1-late':('p4',6),'f1-sphinx-repeat':('p4',6),
       'f2-final':('p4',6),'f3':('p4',4),'f4-final':('p4',1),'handoff-density':('p4',16)}


def main():
    records=[]
    for cell,(phase,count) in CELLS.items():
        data=load_report(cell,phase);assert data and data['passed'],cell
        runs=data.get('runs',[])
        if count is not None:assert len(runs)==count,(cell,len(runs))
        assert not any(data.get('cleanup',{}).values()),cell
        observations=0
        for run in runs:
            assert run['passed'] and run['cgroup_removed'],(cell,run.get('variant'))
            assert not any(run['cleanup'].values()) and not run.get('cleanup_errors'),cell
            for observation in run.get('observations',[]):
                assert observation['body_io_fds'] and all(fd['direct'] for fd in observation['body_io_fds']),cell
                observations+=1
        if cell=='p3-final':
            assert data['lifecycle_passed']
            reuse=next(s for s in data['steps'] if s.get('report_then_reuse'))
            assert reuse['bytes']==32<<20 and reuse['proven_reused_pages']>0
            fork=next(s for s in data['steps'] if s.get('direct_fork'))
            assert fork['children']==4 and fork['new_source_shared_pages']==8192 and fork['write_isolation']
            assert any(s.get('parent_deleted') and s.get('restored') and s.get('second_snapshot') for s in data['steps'])
            assert any(s.get('pause_stop_build_from_paused_state') and s['old_pid_gone'] for s in data['steps'])
            faults=[s for s in data['steps'] if 'fault' in s]
            assert {s['fault'] for s in faults}=={'seal','root','ram'}
            assert all(s['terminal'] and s['no_snapshot_published'] for s in faults)
        if cell=='p3-compact-final':
            assert {r['case'] for r in runs}=={'P3-C1','P3-C2','P3-C3-GUP'}
            for run in runs:
                assert run['private_cow_bytes_preserved']
                if run['case']=='P3-C3-GUP':
                    assert run['gup_pinned_mapping_preserved'] and run['unlinked_after_unlock']
                    assert run['pinned_before'] and run['drain_before']['drain_skipped_pinned']>0
                    assert not run['drain_after']['pinned_retired_bindings']
                else:
                    assert run['old_sources_unlinked']
                    assert run['compact_small']['shared_pages']==run['compact_small']['pages']==4
                    assert run['new_big']['shared_pages']==run['new_big']['pages']==8192
                    if run['case']=='P3-C2':assert run['old_sibling_unchanged']
        if cell.startswith('f1-'):
            assert all(data['equivalence'][key] for key in
                ('all_branch_patches_byte_equal','tool_exit_codes_equal','test_counts_equal')),cell
        if cell in ('f2-final','f4-final'):
            for run in runs:
                assert len(run['generations'])==12
                for generation in run['generations']:
                    assert generation['sharing']['pages']==generation['sharing']['shared_pages']==4096
                    if run['variant']=='compact':
                        assert max(generation['live_sources'],generation['live_nodes'])<run['slot_budget']
                if run['variant']=='compact':assert sum(bool(g['compaction']) for g in run['generations'])>=3
        if cell=='f3':
            for run in runs:
                assert run['old_branch_bytes_unchanged']
                assert run['hot_duplicate_bytes']==(0 if run['variant']=='selective' else 64<<20)
                assert all(h['new_children']['shared_pages']==8192 for h in run['hot_layers'])
        host=RESULTS/cell/'benchmark-host.json'
        if host.exists():
            state=json.loads(host.read_text())
            assert state['restored'] and state['ksm_during']==0,cell
            assert all(p['scaling_min_freq']==p['scaling_max_freq']=='2000000'
                       for p in state['configured'].values()),cell
        gc_steps=already_removed=0
        for trace in (RESULTS/cell).glob('runs/lab-*/results/runs/*/*/native-gc.jsonl'):
            for line in trace.read_text().splitlines():
                step=json.loads(line);gc_steps+=1;already_removed+=step.get('already_removed',0)
                assert step['scanned_entries']<=64 and step['examined']<=64 and not step['errors'],trace
        records.append(dict(cell=cell,passed=True,runs=len(runs),direct_io_observations=observations,
            gc_steps_checked=gc_steps,already_removed=already_removed,cleanup_zero=True,
            host_restored=True if host.exists() else None))
    result=dict(passed=True,cells=records,
        scope='Correctness, measurement invariants and cleanup; performance deltas are reported separately.')
    (EXPERIMENT/'validation-final.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))


if __name__=='__main__':main()
