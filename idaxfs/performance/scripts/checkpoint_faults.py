"""Real VM checkpoint interruptions, retry and independent retained-cut replay."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from demand_branch import branch
from native_e1 import Native,Guest,save
from native_memory import restore_memory
from native import NativeBindings
from native_catalog import NativeCatalog
from native_e2 import check_kernel


def transient_fds(guest):
    leaked=[]
    for fd in Path(f'/proc/{guest.vm.process.pid}/fd').iterdir():
        try:name=os.readlink(fd)
        except FileNotFoundError:continue
        if name.endswith('/ram.state') or 'memfd:idax-prefault' in name:leaked.append(name)
    return leaked


def close_child(child,sessions):
    check_kernel(child.guest)
    child.close()
    if child.catalog:child.catalog.records.close()
    if getattr(child,'prepared',None):child.prepared.close()
    sessions.remove(child)


def replay(parent,sessions,work,raw,packed,args,cut):
    child=type(parent).__new__(type(parent));child.work=work;work.mkdir()
    child.system='native';child.packed=packed
    child.backend=child.guest=child.bindings=child.catalog=None;child.snapshots=[]
    child.diagnostic=child.trace_freeze=False;sessions.append(child)
    child.backend=Native(work/'active',packed,snapshot=cut/'disk.json',image_bytes=raw.stat().st_size,
        direct_io=True,cpu_affinity=list(range(16,24)))
    child.guest=Guest(work/'vm',child.backend.device,profile=args.profile,script='native_checkpoint_guest.py',
        shared_device=True,reporting=True,deferred=True,root_snapshot=cut/'root.qcow2',external_sources=True,
        reporting_order=args.reporting_order,file_thp=args.file_thp,aperture_bytes=args.aperture_bytes,
        expedited_rcu=True,vcpu_cpus=[1,3,5,7],control_cpus=list(range(16,24)))
    child.guest.active_descriptors=True
    restored=restore_memory(child.guest,json.loads((cut/'memory/memory.json').read_text()))
    child.bindings=NativeBindings(child.backend,child.guest)
    child.catalog=NativeCatalog.restore_prepared_state(child.bindings,cut/'memory/catalog.json')
    child.prepared=getattr(child.catalog.records,'base',None)
    child.call('thaw')
    verified=child.call('mapping-verify',file='shared')
    stopped=child.stop();close_child(child,sessions)
    return dict(restore=restored,verified=verified,stopped=stopped)


def faults(parent,sessions,work,output,raw,packed,args):
    options=SimpleNamespace(**vars(args));options.fanout_pipeline='auto'
    result=dict(boundaries=[])
    cut=work/'confirmed';cut.mkdir()
    result['confirmed']=branch(parent,sessions,cut,output,raw,packed,'native',options)
    for child in list(sessions[1:]):
        child.stop();close_child(child,sessions)
    options.trajectory_prepared=True
    points=['after-unmount','after-freeze','after-seal','during-catalog','after-catalog',
            'during-memory','after-memory','after-root','during-child']
    block=hasattr(parent.catalog,'block_state')
    if block:points.insert(3,'during-block-sources')
    for n,point in enumerate(points):
        parent.call('mapping-write',file='shared',offset=(32+n)*4096,bytes=4096,byte=100+n,sync=True)
        options.generation=10+n*2;options.fault_point=point
        attempt=work/point;attempt.mkdir();original=parent.guest.call;injected=[]
        def call(operation,**kwargs):
            value=original(operation,**kwargs)
            publication=(operation=='catalog-block-root' and kwargs.get('action')==
                         ('sources' if point=='during-block-sources' else 'commit')) if block else operation=='catalog-publish'
            if publication and not injected:
                injected.append(True);raise RuntimeError('injected '+point+' lost acknowledgement')
            return value
        if point in ('during-catalog','during-block-sources'):parent.guest.call=call
        try:
            branch(parent,sessions,attempt,output,raw,packed,'native',options)
        except Exception as error:
            if point!='during-child':assert 'injected' in str(error),str(error)
            cleanup=getattr(error,'checkpoint_cleanup',{})
            assert cleanup.get('parent_resumed'),cleanup
            states=[child.guest.vm.qmp.execute('query-status') for child in sessions[1:]]
            if point=='during-child':assert any(s['status']=='paused' for s in states),states
            transient=[transient_fds(s.guest) for s in sessions]
            assert not any(transient),transient
            row=dict(point=point,error=str(error),cleanup=cleanup,child_states=states,transient_fds=transient)
        else:raise AssertionError('fault did not fire: '+point)
        finally:parent.guest.call=original
        for child in list(sessions[1:]):close_child(child,sessions)
        options.fault_point=None
        row['parent_verified']=parent.call('mapping-verify',file='shared')
        row['retry']=parent.checkpoint([],options.generation+1)
        row['retained_replay']=replay(parent,sessions,work/('replay-'+point),raw,packed,args,cut)
        result['boundaries'].append(row)
        save(output/'checkpoint-faults-progress.json',result)
    parent.call('mapping-verify',file='shared')
    result['all_boundaries_recovered']=True
    return result
