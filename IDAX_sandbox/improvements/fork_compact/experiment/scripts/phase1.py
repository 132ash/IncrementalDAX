"""Real agent replay ablations. Selected through a tiny cell wrapper."""
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path('/mnt/IDAX_sandbox')
sys.path[:0] = [str(ROOT/'scripts/paper_eval'), str(ROOT/'tests'), str(ROOT/'scripts')]
from common import p4, select_task, run_graph, equivalence, save, snapshot_artifacts, observe, finish_record
from lifecycle import processes, cleanup_wait, native_server_fds


class PrefixUnstable(RuntimeError):
    pass


def validate_prefix(record,parent,output):
    """Exclude volatile Xarray discovery failure before any fork is timed."""
    trace=next((r for r in record['actions'] if r['segment']=='trace_index_state'),None)
    if not trace or trace['actions'][0]['exit_code']!=1:return
    p4.collect(parent,output,'backbone')
    diagnostic='''import subprocess,json
rows=[]
for n in range(8):
 p=subprocess.run(['find','/','-maxdepth','5','-name','numpy','-type','d'],capture_output=True,text=True)
 rows.append(dict(exit_code=p.returncode,stdout=p.stdout,stderr=p.stderr))
print(json.dumps(rows))
'''
    record['find_diagnostic']=json.loads(p4.cli('exec',parent['sid'],'--','python3','-c',diagnostic))
    for row in record['find_diagnostic']:
        for line in row['stderr'].splitlines():
            if not (('/proc/' in line or '/sys/' in line) and 'No such file or directory' in line):
                raise RuntimeError('unexpected filesystem traversal failure: '+line)
    record['excluded_before_fork']='trace_index_state/001 returned 1; no fork latency sampled'
    raise PrefixUnstable(record['excluded_before_fork'])


def prefix_trial(number,output,graph):
    """The exact E1 prefix and three-child fork, without replaying later work.

    Used for component ablations; full seven-branch E1 remains the regression
    gate. Verify current repository bytes in every child before cleanup.
    """
    cgroup=Path('/sys/fs/cgroup/idax-fork-prefix');cgroup.mkdir()
    os.environ['IDAX_FORK_TIMELINE']=str(output/'fork-timeline.jsonl')
    server,log=p4.start_service('idax',output,cgroup)
    before,devices,fds=processes(),set(Path('/dev').glob('ublkb*')),native_server_fds()
    owned=[];record=dict(mode='idax',round=number,passed=False,actions=[],observations=[],fork_ns=[],
        scope='E1 prefix and early fork only; full E1 checked separately')
    try:
        parent=p4.start();owned.append(parent);p4.install_trace(parent)
        for name in graph['backbone'][:2]:record['actions'].append(p4.segment(parent,name,'backbone'))
        # Reject a known volatile /proc traversal outcome BEFORE observing or
        # timing the fork. Preserve every excluded action and diagnostic; do
        # not normalize exit codes, change the frozen command, or select on time.
        trace=next((r for r in record['actions'] if r['segment']=='trace_index_state'),None)
        if trace and trace['actions'][0]['exit_code']==1:
            p4.collect(parent,output,'backbone')
            diagnostic='''import subprocess,json
rows=[]
for n in range(8):
 p=subprocess.run(['find','/','-maxdepth','5','-name','numpy','-type','d'],capture_output=True,text=True)
 rows.append(dict(exit_code=p.returncode,stdout=p.stdout,stderr=p.stderr))
print(json.dumps(rows))
'''
            record['find_diagnostic']=json.loads(p4.cli('exec',parent['sid'],'--','python3','-c',diagnostic))
            for row in record['find_diagnostic']:
                for line in row['stderr'].splitlines():
                    if not (('/proc/' in line or '/sys/' in line) and 'No such file or directory' in line):
                        raise RuntimeError('unexpected filesystem traversal failure: '+line)
            record['excluded_before_fork']='trace_index_state/001 returned 1; no fork latency sampled'
            raise PrefixUnstable(record['excluded_before_fork'])
        tick=time.monotonic_ns()
        result=p4.http('/sandboxes/'+parent['sid']+'/fork',{'count':3})
        record['fork_ns'].append(time.monotonic_ns()-tick)
        children=[p4.locate(r['sandbox']['sandboxID']) for r in result if r.get('sandbox')]
        owned.extend(children);assert len(children)==3,result
        captures=snapshot_artifacts();assert len(captures)==1,captures
        captures[0]['operation']='early-fork';record['capture_timings']=captures
        record['observations'].append(observe([parent,*children],cgroup,output,'early-fork-ready'))
        expected=p4.cli('exec',parent['sid'],'--','git','-C','/testbed','diff','--binary')
        for child in children:
            assert p4.cli('exec',child['sid'],'--','git','-C','/testbed','diff','--binary')==expected
        record['repository_diff_equal']=True
        p4.collect(parent,output,'backbone')
        finish_record(record,cgroup);record['passed']=True
    finally:
        for vm in owned:p4.cli('delete',vm['sid'])
        record['cleanup']=cleanup_wait(before,devices)
        record['cleanup']['new_native_server_fds']=[r for r in native_server_fds() if r not in fds]
        assert not any(record['cleanup'].values()),record['cleanup']
        p4.stop_service(server,log,cgroup);cgroup.rmdir();record['cgroup_removed']=True
        save(output/'result.json',record)
    return record


def run(task, variants, rounds=2, snapshot_before_late=True, prefix_only=False):
    os.environ.update(IDAX_IMAGE_GC='off', IDAX_RAM_ZEROED='on', IDAX_CAPTURE_HANDOFF='on',
        IDAX_VSOCK_RECONNECT='fast', IDAX_RESTORE_PREFAULT_BYTES='131072',
        IDAX_NATIVE_GC='off', IDAX_COMPACT_MODE='off', IDAX_RETIRED_BINDINGS='off')
    identity, graph = select_task(task)
    root=ROOT/'results/runs'/('fork-compact-'+task+'-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()))
    root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report=dict(phase='fork_compact Phase 1',task=task,identity=identity,passed=False,
        run=str(root.relative_to(ROOT)),runs=[])
    paths=[]
    defaults=dict(IDAX_HANDOFF_BATCH='off',IDAX_BUNDLE_BATCH_SYNC='off',IDAX_GUEST_REPLY_BATCH='on',IDAX_BROKER_READY_POLL='off',
        IDAX_PRE_FREEZE_SYNC='off',IDAX_NATIVE_QUEUES='1')
    try:
        path=root/'warm-idax';path.mkdir();p4.warm('idax',path)
        for n in range(1,rounds+1):
            for label,settings in (variants if n%2 else list(reversed(variants))):
                os.environ.update(defaults);os.environ.update(settings)
                p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                path=root/f'r{n}-{label}';path.mkdir()
                print(f'FORK_COMPACT_START {task} {n} {label}',flush=True)
                if prefix_only:
                    for attempt in range(4):
                        try:row=prefix_trial(n,path,graph);break
                        except PrefixUnstable:
                            report.setdefault('excluded_prefixes',[]).append(str(path.relative_to(ROOT)))
                            save(root/'result.json',report)
                            if attempt==3:raise
                            os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                            p4.clear_owned_snapshots()
                            path=root/f'r{n}-{label}-retry{attempt+1}';path.mkdir()
                else:row=run_graph('idax',n,path,graph,snapshot_before_late=snapshot_before_late)
                paths.append(path)
                row.update(variant=label,settings={k:os.environ[k] for k in defaults},
                    snapshot_before_late=snapshot_before_late,
                    raw_directory=str(path.relative_to(ROOT)))
                report['runs'].append(row);save(root/'result.json',report)
                print(json.dumps(dict(done=label,round=n,fork_ns=row['fork_ns'],
                    captures=row['capture_timings'])),flush=True)
        if not prefix_only:report['equivalence']=equivalence(paths,report['runs'],list(graph))
        else:
            vectors=[[a['exit_code'] for segment in row['actions'] for a in segment['actions']]
                     for row in report['runs']]
            assert all(v==vectors[0] for v in vectors)
            report['equivalence']=dict(prefix_exit_codes_equal=True,repository_diffs_equal=True,full_replay=False)
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:
        save(root/'result.json',report);save(ROOT/'results/p4.json',report)

