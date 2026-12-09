#!/usr/bin/env python3
"""Read-only hard gates for the perf/fairness smoke artifacts (no VM actions)."""
import argparse
import json
from pathlib import Path
import re
import sys

REPO=Path(__file__).resolve().parents[4]
sys.path.insert(0,str(REPO/'evaluation/AgentSandboxBench/scripts'))
from export_paper_artifacts import audit_records,collect_records
from prepared_image_cache import validate_cache

BACKENDS={'overlaybd-preserve','overlaybd-damon','overlaybd-ksm','idax-static-base','idax-full'}
MIB=2**20


def read(path):return json.loads(Path(path).read_text())


def accepted(root,phase):
    matrix=read(root/'smoke-results'/phase/'matrix.json')
    assert matrix['status']=='PASS',(phase,matrix['status'])
    rows={}
    for attempt in matrix['attempts']:
        if attempt['status']!='PASS':continue
        directory=root/'smoke-results'/phase/f"attempt-{attempt['attempt']:04}"
        result=read(directory/'result.json')
        assert result==attempt['result'],'matrix differs from raw result'
        rows[attempt['case']['backend']]=(directory,result)
    return rows


def common(directory,result):
    assert result['status']=='PASS' and result['host_total_cpu']['complete']
    cleanup=result['service_cleanup'];assert cleanup['verified']
    assert not any(cleanup[k] for k in ('processes','ublk','source_fds','unexpected_vms','errors','unreleased_sandbox_handles'))
    assert result['prepared_cache_verified']
    prepared=read(Path(result['prepared_cache_root'])/'prepared.json')
    validate_cache(prepared['root'],prepared['files'])
    assert 0<=result['pre_run_backing_resident_bytes']<64*MIB
    assert result['image_prewarm_elapsed_ns']>=0 and result['pfn_pool_prewarm_ns']>0
    assert Path(result['preparation_cgroup']).name.startswith('asb-prep-')
    service=read(directory/'service-identity.json')
    assert Path(service['cgroup']).name.startswith('asb-eval-')
    assert service['cgroup']!=result['preparation_cgroup']
    probe=read(directory/'pfn-probes/cleanup.json')
    assert not probe['errors'] and len(probe['workers'])==8
    assert all(w['owned_tracer_exited'] and w['tracer_returncode']==0 for w in probe['workers'])
    assert all(w[key] for w in probe['workers'] for key in (
        'compiled_programs_released','filemap_events_detached','syscall_events_detached','owned_map_fds_closed'))
    for observation in result['observations']:
        assert observation['within_one_second'] and 0<=observation['monitor_pause_ns']<10**9,observation['label']
        assert 0<=observation['preparation_ns']<50*10**6
        assert 0<=observation['census_to_pause_ns']<100*10**6
        assert observation['file_cache_pfn_bytes'] is not None
        assert observation==dict(read(directory/('pfn-'+observation['label'])/'calibration.json'),label=observation['label'])
        if result['monitor_profile']=='calibrated':assert observation['raw_binary_bytes']==0
    assert all(r['monitor_pause_ns']<10**9 for r in result['monitor_records']),'audit-inclusive pause exceeds budget'
    keys=('status','elapsed_ns','elapsed_excluding_observer_ns','memory_peak_bytes','pre_run_backing_resident_bytes',
          'image_prewarm_elapsed_ns','pfn_pool_prewarm_ns','image_cache_reused','completed_rollouts','terminal_sample_policy')
    fields=('label','live_vm_count','total_host_pfn_bytes','file_cache_pfn_bytes','idax_native_body_pfn_bytes',
            'idax_native_index_pfn_bytes','ram_snapshot_backing_pfn_bytes','monitor_pause_ns','preparation_ns',
            'census_to_pause_ns','calibration_ns','within_one_second','raw_binary_bytes')
    return dict({k:result.get(k) for k in keys},cpu_complete=True,cleanup_verified=True,
        host_cpu_usec=result['host_total_cpu']['usage_usec'],ksmd_cpu_usec=result['host_total_cpu']['components_usec']['ksmd'],
        observations=[{k:o[k] for k in fields} for o in result['observations']])


def verify(root):
    root=Path(root).resolve();cold={};tree={};density_rows=[]
    rows=accepted(root,'cold-matrix');assert set(rows)==BACKENDS
    for name,(directory,result) in rows.items():
        assert 0<result['memory_peak_bytes']<4.5*2**30
        assert result['terminal_sample_policy']=='completed_cold_group_before_retire'
        observations={o['label']:o for o in result['observations']}
        assert observations['before_final_retire']['live_vm_count']==2
        assert observations['all_done']['live_vm_count']==0 and observations['all_done']['file_cache_pfn_bytes']==0
        ready=observations['after_fork_ready'];assert ready['live_vm_count']==2
        caps=result['guest_capabilities'];assert len(caps)==2
        assert all(c['damon_enabled']==('Y' if name=='overlaybd-damon' else 'N') for c in caps)
        assert all((c['kdamond_pid']>0)==(name=='overlaybd-damon') for c in caps)
        if name=='overlaybd-ksm':
            assert all(s['ksm_merge_any']==s['ksm_mergeable']=='yes' for s in result['vmm_ksm_states'])
            assert result['host_total_cpu']['components_usec']['ksmd']>0
        value=common(directory,result)
        if name.startswith('overlaybd-'):
            commits=[f for f in ready['files'] if Path(f['path']).name=='overlaybd.commit']
            assert commits
            resident=sum(f['resident_pages']*4096 for f in commits)
            assert resident<64*MIB
            # 100..600 MiB in the plan is an estimate, not a minimum allocation:
            # trust the exact nonzero PFN union and reject the previous GiB scale.
            assert 0<ready['file_cache_pfn_bytes']<600*MIB
            value['ready_overlaybd_commit_resident_bytes']=resident
        cold[name]=value
    assert len({r['memory_peak_bytes'] for r in cold.values()})>1
    rows=accepted(root,'tree');assert set(rows)=={'overlaybd-preserve','idax-static-base','idax-full'}
    for name,(directory,result) in rows.items():
        assert result['peak_live']==3 and result['completed_rollouts']==2
        assert next(o for o in result['observations'] if o['label']=='all_done')['live_vm_count']==3
        for record in result['monitor_records']:
            assert not record['audit']['missing'] and record['audit']['page_evidence']['status']=='PASS'
        tree[name]=common(directory,result)
    branch=read(root/'branch-acceptance.json');assert branch['status']=='PASS' and branch['final_patches_byte_identical']
    density=read(root/'smoke-results/density/density.json');assert density['status']=='PASS'
    assert [r['concurrency'] for r in density['rows']]==[1,2]
    for row in density['rows']:
        result=row['result']
        assert result['memory_limits']=={'memory.max':str(16*2**30),'memory.swap.max':'0'}
        assert result['memory_events']['oom_kill']==0
        density_rows.append(dict(concurrency=row['concurrency'],memory_limits=result['memory_limits'],
            memory_events=result['memory_events'],**common(root/'smoke-results/density'/str(row['concurrency']),result)))
    assert density['density_is_lower_bound'] and density['max_oom_free_concurrency']==2
    records,inventory=collect_records(root/'smoke-results');paper=audit_records(records,inventory)
    assert paper['status']=='PASS',paper['failures']
    assert read(root/'paper-smoke/summary.json')['status']=='PASS'
    assert (root/'paper-smoke/measurements.csv').is_file() and (root/'paper-smoke/statistics.csv').is_file()
    host=read(root/'host-after.json');assert host['restored']
    tests=(root/'offline.log').read_text()
    assert 'status=PASS scope=platform-offline' in tests and '\nOK\n' in tests
    count=int(re.search(r'Ran (\d+) tests',tests)[1])
    return dict(status='PASS',cold=cold,tree=tree,branch_acceptance=branch,
        density=dict(memory_cap_gib=16,max_oom_free_concurrency=2,density_is_lower_bound=True,rows=density_rows),
        paper=dict(paper,inventory=inventory),host_restore=host,tests=dict(platform_unittest=count,platform_offline='PASS'),
        failed_attempts=[dict(source=r['source'],attempt=r.get('attempt'),backend=r.get('backend'),error=r.get('error'),
                             rollout_started=r.get('rollout_started')) for r in records if r['status']=='FAIL'])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('artifacts',type=Path)
    args=parser.parse_args();value=verify(args.artifacts)
    print(json.dumps(value,ensure_ascii=False,indent=2))
