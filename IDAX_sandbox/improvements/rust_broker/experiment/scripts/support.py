"""Reuse the accepted workloads, recording this experiment in its own cells."""
from pathlib import Path
import sys
import os
import time
import json

PREVIOUS=Path('/host/improvements/fork_compact/experiment/scripts')
sys.path.insert(0,str(PREVIOUS))
from phase1 import ROOT, prefix_trial, validate_prefix, PrefixUnstable
from common import p4, select_task, run_graph, equivalence, save


def settings(impl='rust',combined='off'):
    values=dict(IDAX_BROKER_IMPL=impl,IDAX_NATIVE_COMBINED_START=combined,
        IDAX_IMAGE_GC='off',IDAX_RAM_ZEROED='on',IDAX_CAPTURE_HANDOFF='on',
        IDAX_RESTORE_PREFAULT_BYTES='131072',IDAX_VSOCK_RECONNECT='fast',
        IDAX_PRE_FREEZE_SYNC='off',IDAX_NATIVE_QUEUES='1',IDAX_REPLAY_DRAIN_HEAD='1',
        IDAX_COMPACT_MODE='auto',IDAX_COMPACT_SELECTIVE='on')
    for key in ('IDAX_GUEST_REPLY_BATCH','IDAX_HANDOFF_BATCH','IDAX_BUNDLE_BATCH_SYNC',
                'IDAX_BROKER_READY_POLL','IDAX_RETIRED_BINDINGS','IDAX_NATIVE_GC','IDAX_BINDING_DRAIN'):
        values[key]='on'
    os.environ.update(values)
    return values


def broker_processes():
    rows=[]
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            command=path.read_bytes()
            if b'/broker.py\0' in command:rows.append(dict(pid=int(path.parent.name),command=command.replace(b'\0',b' ').decode()))
        except OSError:pass
    return rows


def instrument_processes():
    """Attach live process evidence to every PFN observation, outside timing."""
    import common
    original=common.observe
    def observe(*args,**kwargs):
        row=original(*args,**kwargs)
        row['python_broker_processes']=broker_processes()
        if os.environ.get('IDAX_BROKER_IMPL')=='rust':assert not row['python_broker_processes'],row['python_broker_processes']
        return row
    common.observe=observe
    # prefix_trial imported observe directly when its module was loaded.
    import phase1
    phase1.observe=observe


def prefix_matrix(variants,rounds=2,phase='B2'):
    settings();instrument_processes()
    identity,graph=select_task('xarray-6992')
    root=ROOT/'results/runs'/('rust-broker-'+phase.lower()+'-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report=dict(phase=phase,task='xarray-6992',identity=identity,passed=False,run=str(root.relative_to(ROOT)),runs=[])
    try:
        warm=root/'warm';warm.mkdir();p4.warm('idax',warm)
        for n in range(1,rounds+1):
            for label,impl,combined in (variants if n%2 else list(reversed(variants))):
                configured=settings(impl,combined)
                for attempt in range(4):
                    p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                    path=root/(f'r{n}-{label}'+(f'-retry{attempt}' if attempt else ''));path.mkdir()
                    os.environ['IDAX_NATIVE_GC_TRACE']=str(path/'native-gc.jsonl')
                    starts=[];original=p4.start
                    def start():
                        tick=time.monotonic_ns();value=original();starts.append(time.monotonic_ns()-tick);return value
                    p4.start=start
                    try:
                        row=prefix_trial(n,path,graph)
                        break
                    except PrefixUnstable:
                        report.setdefault('excluded_prefixes',[]).append(str(path.relative_to(ROOT)));save(root/'result.json',report)
                        if attempt==3:raise
                    finally:p4.start=original
                row.update(variant=label,settings=configured,start_ns=starts[0],raw_directory=str(path.relative_to(ROOT)))
                report['runs'].append(row);save(root/'result.json',report)
                print(json.dumps(dict(event=phase,round=n,variant=label,start_ms=starts[0]/1e6,fork_ms=row['fork_ns'][0]/1e6,passed=row['passed'])),flush=True)
        vectors=[[a['exit_code'] for segment in row['actions'] for a in segment['actions']] for row in report['runs']]
        assert all(v==vectors[0] for v in vectors)
        report['equivalence']=dict(prefix_exit_codes_equal=True,repository_diffs_equal=all(r['repository_diff_equal'] for r in report['runs']))
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:save(root/'result.json',report);save(ROOT/'results/p4.json',report)


def full_matrix(task,snapshot_before_late=True):
    settings();instrument_processes()
    identity,graph=select_task(task)
    root=ROOT/'results/runs'/('b1-'+task+'-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report=dict(phase='B1' if snapshot_before_late else 'B1-independent-late',task=task,identity=identity,
        passed=False,snapshot_before_late=snapshot_before_late,run=str(root.relative_to(ROOT)),runs=[])
    paths=[]
    try:
        for mode in ('overlaybd','idax'):
            path=root/('warm-'+mode);path.mkdir();p4.warm(mode,path)
        for n in (1,2):
            labels=('overlaybd','python_broker','rust_broker')
            for label in (labels if n==1 else reversed(labels)):
                configured=settings('python' if label=='python_broker' else 'rust',os.environ.get('IDAX_BENCH_COMBINED','on'))
                mode='overlaybd' if label=='overlaybd' else 'idax'
                print(f'B1_START {task} {n} {label}',flush=True)
                for attempt in range(4):
                    p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                    path=root/(f'r{n}-{label}'+(f'-retry{attempt}' if attempt else ''));path.mkdir()
                    os.environ['IDAX_NATIVE_GC_TRACE']=str(path/'native-gc.jsonl')
                    try:
                        row=run_graph(mode,n,path,graph,snapshot_before_late=snapshot_before_late,prefix_check=validate_prefix);break
                    except PrefixUnstable:
                        report.setdefault('excluded_prefixes',[]).append(str(path.relative_to(ROOT)));save(root/'result.json',report)
                        if attempt==3:raise
                row.update(variant=label,settings=configured,raw_directory=str(path.relative_to(ROOT)))
                paths.append(path);report['runs'].append(row);save(root/'result.json',report)
                print(json.dumps(dict(event='B1',task=task,round=n,variant=label,early_ms=row['fork_ns'][0]/1e6,late_ms=row['fork_ns'][1]/1e6,passed=row['passed'])),flush=True)
        report['equivalence']=equivalence(paths,report['runs'],list(graph))
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:save(root/'result.json',report);save(ROOT/'results/p4.json',report)
