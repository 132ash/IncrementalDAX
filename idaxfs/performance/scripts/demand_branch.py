"""Four VM fanout; unchanged cold ranges, handoff, PFNs and write isolation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import time
from native_e1 import ROOT, Guest, Native, OverlayBD, run, save
from native_stages import durable
from native_memory import save_memory,restore_memory
from memory_footprint import trim_controller
from sparse_agent import Monitor,pin,processes


def boundary(args,name):
    if getattr(args,'fault_point',None)==name:raise RuntimeError('injected checkpoint boundary: '+name)


def branch(parent,sessions,work,output,raw,packed,system,args):
    previous=getattr(parent,'checkpoint_boundary',None)
    if getattr(args,'fault_point',None):parent.checkpoint_boundary=lambda name:boundary(args,name)
    parent.guest.memory_fault=getattr(args,'fault_point',None)=='during-memory'
    try:
        return _branch(parent,sessions,work,output,raw,packed,system,args)
    except BaseException as error:
        cleanup={}
        try:
            qmp=parent.guest.vm.qmp
            if getattr(parent,'checkpoint_broken',False):
                qmp.execute('stop');cleanup['parent_paused']=True
            else:
                state=qmp.execute('query-migrate').get('status')
                if state in ('setup','active','pre-switchover','device'):
                    qmp.execute('migrate_cancel');deadline=time.monotonic()+3
                    while qmp.execute('query-migrate').get('status') in ('setup','active','pre-switchover','device'):
                        if time.monotonic()>deadline:raise TimeoutError('migration cancellation')
                        time.sleep(.01)
                qmp.execute('cont')
                parent.call('thaw-if-frozen');cleanup['parent_resumed']=True
        except BaseException as failed:
            cleanup['cleanup_error']=str(failed)
            try:parent.guest.vm.qmp.execute('stop');cleanup['parent_paused']=True
            except Exception:pass
        error.checkpoint_cleanup=cleanup
        save(work/'checkpoint-failure.json',dict(error=str(error),cleanup=cleanup))
        raise
    finally:
        parent.guest.memory_fault=False
        if previous is None:
            if hasattr(parent,'checkpoint_boundary'):del parent.checkpoint_boundary
        else:parent.checkpoint_boundary=previous


def _branch(parent,sessions,work,output,raw,packed,system,args):
    mark=getattr(args,'phase_hook',lambda name:None)
    replay=getattr(args,'replay_suffix',None)
    application=args.stage in ('app-branch','trajectory-a') or replay is not None
    file=args.replay_observe_file if replay else 'branch-marker' if application else 'shared'
    command='cd /testbed && /opt/miniconda3/envs/testbed/bin/python -c "import numpy, xarray; print(xarray.__version__)"'
    if getattr(args,'trajectory_prepared',False):
        prefix={'trajectory_prepared':True}
    elif application:
        fixture=json.loads((ROOT/'build/sparse-agent-fixtures/xarray-6992/fixture.json').read_text())
        parent.call('agent-setup',env=fixture['env'],baseline={'offline':[]},discover=False)
        prefix=parent.call('agent-action',command=command,timeout_seconds=120)
        assert prefix['exit_code']==0,prefix
        parent.call('catalog-branch-marker')
    if not getattr(args,'trajectory_prepared',False):
        parent.call('mapping-open',file=file,aliases=1)
        scan=parent.call('mapping-scan',file=file)
        if not application:prefix=scan
        parent.call('mapping-write',file=file,bytes=(4096 if application else 4<<20),byte=82)
    started=time.perf_counter_ns()
    prepare_started=started
    variant=getattr(args,'variant','c1')
    single=getattr(args,'fanout_pipeline','auto')=='auto' and variant not in ('n0','s0','c0','c0-repeat','p1','p2','p2fd','p3','p4fd','p4flush')
    if single:
        parent.call('unmount-host');unmounted=time.perf_counter_ns();boundary(args,'after-unmount')
        with parent.catalog.frozen() if parent.catalog else nullcontext():
            cp=parent.checkpoint([],getattr(args,'generation',1),fanout=True,hold_frozen=True)
            checkpoints_done=time.perf_counter_ns()
            hot=parent.catalog.hot() if parent.catalog else None;hot_done=time.perf_counter_ns()
        disk=work/'disk.json';durable(disk,json.loads(Path(cp['snapshot']).read_text()))
        resealed=time.perf_counter_ns()
        save_breakdown=dict(unmount_ns=unmounted-started,checkpoint_ns=checkpoints_done-unmounted,
            hot_ns=hot_done-checkpoints_done,disk_config_ns=resealed-hot_done)
    else:
        cp=parent.checkpoint([],getattr(args,'generation',1),fanout=True)
        checkpoints_done=time.perf_counter_ns()
        hot=parent.catalog.hot() if parent.catalog else None
        hot_done=time.perf_counter_ns()
        parent.call('unmount-host')
        unmounted=time.perf_counter_ns()
        parent.call('freeze')
        refrozen=time.perf_counter_ns()
        if system=='native':
            source=Path(parent.backend.call('checkpoint')['snapshot_config']);disk=work/'disk.json'
            durable(disk,json.loads(source.read_text()))
        else:
            parent.backend.checkpoint(getattr(args,'generation',1)+1);disk=work/'disk.json'
            durable(disk,dict(lowers=[dict(file=str(p)) for p in [packed/'base.data',*parent.snapshots]],upper={}))
        resealed=time.perf_counter_ns()
        save_breakdown=dict(checkpoint_ns=checkpoints_done-started,hot_ns=hot_done-checkpoints_done,
            unmount_ns=unmounted-hot_done,refreeze_ns=refrozen-unmounted,reseal_ns=resealed-refrozen)
    backing=[packed/'base.data',*parent.work.rglob('*.data'),
        *parent.work.rglob('*.nodes'),*packed.parent.glob('*.nodes')]
    record=save_memory(parent.guest,work/'memory',backing,hot_ranges=hot)
    memory_done=time.perf_counter_ns()
    boundary(args,'after-memory')
    catalog_snapshot=parent.catalog.save_prepared_state(work/'memory/catalog.json') if parent.catalog and hasattr(parent.catalog,'save_prepared_state') else None
    catalog_done=time.perf_counter_ns()
    root=work/'root.qcow2';run('cp','--reflink=auto',parent.work/'vm/main.qcow2',root)
    root_copied=time.perf_counter_ns()
    with root.open('rb') as stream:os.fsync(stream.fileno())
    fd=os.open(work,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)
    boundary(args,'after-root')
    save_ns=time.perf_counter_ns()-started
    save_breakdown.update(memory_ns=memory_done-resealed,catalog_ns=catalog_done-memory_done,
        root_copy_ns=root_copied-catalog_done,root_sync_ns=save_ns-(root_copied-started))
    mark('saved')
    source_group=None
    source_future=None
    children=[None]*3
    def restore(n):
        started=time.perf_counter_ns()
        child=type(parent).__new__(type(parent));child.work=work/f'child{n}';child.work.mkdir()
        child.system=system;child.packed=packed;child.backend=child.guest=child.bindings=child.catalog=None
        child.snapshots=[];children[n]=child
        if system=='native':child.backend=Native(child.work/'active',packed,snapshot=disk,image_bytes=raw.stat().st_size,binary=getattr(args,'native_binary',None),direct_io=True,cpu_affinity=list(range(16,24)))
        else:
            source=child.work/'source';source.mkdir();shutil.copyfile(disk,source/'image.json')
            child.backend=OverlayBD(child.work,raw,packed=source,binary=args.baseline,io_engine=2,cpu_affinity=list(range(16,24)))
        child.guest=Guest(child.work/'vm',child.backend.device,profile=args.profile,script='native_checkpoint_guest.py',
            shared_device=system=='native',reporting=True,deferred=True,root_snapshot=root,external_sources=True,
            reporting_order=args.reporting_order,file_thp=args.file_thp,aperture_bytes=args.aperture_bytes,expedited_rcu=True,
            qemu_path=getattr(args,'qemu_path',None),kernel_path=getattr(args,'kernel_path',None),
            prefault_fd=getattr(args,'prefault_fd',None),
            vcpu_cpus=[[1,3,5,7],[8,10,12,14],[9,11,13,15]][n],control_cpus=list(range(16,24)))
        setup_ns=time.perf_counter_ns()-started
        child.guest.active_descriptors=getattr(parent.guest,'active_descriptors',False)
        child.guest.memory_writeback=getattr(parent.guest,'memory_writeback',False)
        child.guest.prefault_preparation=source_future
        incoming=record
        if n==0 and getattr(args,'fault_point',None)=='during-child':
            incoming=dict(record,hot_ranges=[dict(record['hot_ranges'][0],generation=record['hot_ranges'][0]['generation']+1),*record['hot_ranges'][1:]])
        value=restore_memory(child.guest,incoming)
        if child.guest.active_descriptors:
            from native_memory import validate_registration
            value['active_registration']=child.call('catalog-registration')
            value['registration_validation']=validate_registration(record['hot_ranges'],value['active_registration'])
        if parent.catalog and hasattr(parent.catalog,'fork'):
            from native import NativeBindings
            child.bindings=NativeBindings(child.backend,child.guest)
            child.bindings.manager._refresh()
            child.catalog=parent.catalog.fork(child.bindings);child.memory_optimized=True
            child.catalog_input_path=getattr(parent,'catalog_input_path',None)
        return dict(role=f'child{n+1}',start_ns=started,end_ns=time.perf_counter_ns(),
            setup_ns=setup_ns,restore=value,ready_ns=time.perf_counter_ns()-started)
    started=time.perf_counter_ns()
    try:
        prepare_source=variant=='r1'
        def prepare_parent():
            nonlocal source_group
            setup_started=time.perf_counter_ns()
            from prefault_group import PrefaultGroup
            from native_memory import prefault,merge_ranges
            source_group=PrefaultGroup(record)
            if source_group.fd is None:return source_group
            parent.guest.prefault_group=source_group
            try:
                source_started=time.perf_counter_ns()
                source_result=prefault(parent.guest,merge_ranges(record['hot_ranges'],gap=64<<10),source_only=True)
                source_ended=time.perf_counter_ns()
                source_group.measurement=dict(owner='parent',setup_ns=source_started-setup_started,
                    total_ns=source_ended-setup_started,start_ns=source_started,end_ns=source_ended,
                    elapsed_ns=source_ended-source_started,prepared=source_result)
                return source_group
            finally:parent.guest.prefault_group=None
        with ThreadPoolExecutor(max_workers=4 if prepare_source else 3) as pool:
            if prepare_source:source_future=pool.submit(prepare_parent)
            restores=list(pool.map(restore,range(3)))
        source_preparation=source_group.report() if source_group else None
        if source_group and source_group.fd is not None:source_preparation.update(source_group.measurement)
    finally:
        if source_group:source_group.close()
        sessions.extend(child for child in children if child is not None)
    restore_ns=time.perf_counter_ns()-started
    mark('children-ready')
    parent.guest.vm.qmp.execute('cont')
    for s in sessions:s.call('thaw')
    suffix_started=time.perf_counter_ns()
    complete_ready_ns=suffix_started-prepare_started
    def suffix(s):
        if replay:
            return replay(s,sessions.index(s))
        from checkpoint_prepare_control import configure,before_tool,after_tool
        prep=configure(s,args)
        def tool(operation,**kwargs):
            before_tool(prep)
            started=time.perf_counter_ns();value=s.call(operation,**kwargs);ended=time.perf_counter_ns()
            after_tool(prep,s.guest,args)
            return dict(value,host_start_ns=started,host_end_ns=ended)
        delay=sessions.index(s)*getattr(args,'stagger_ms',0)/1000
        if delay:time.sleep(delay)
        if application:
            def action(cmd):
                return tool('agent-action',command=cmd,timeout_seconds=120)
            pytest="cd /testbed && /opt/miniconda3/envs/testbed/bin/python -m pytest xarray/tests/test_groupby.py -k 'dropna or nan' -q"
            if getattr(args,'tool_diagnostic',False):pytest+=' --durations=5'
            actions=[action(cmd) for cmd in [command,command,pytest]]
            assert all(r['exit_code']==0 for r in actions),actions
            if prep:prep.close()
            return dict(first=actions[0],repeat=actions[1],tests=actions[2],preparation=prep.report() if prep else None)
        first=tool('mapping-scan',file=file)
        repeat=tool('mapping-scan',file=file)
        # No parent access to chain before the snapshot; all children use the catalog.
        s.call('mapping-open',file='chain',aliases=1)
        cold=tool('mapping-scan',file='chain')
        pressure=[]
        if getattr(args,'suffix_pressure','normal')=='io':
            for n in range(4):
                pressure.append(tool('mapping-write',file=file,offset=32<<20,bytes=16<<20,
                                     byte=110+n+sessions.index(s)*4,sync=True))
        if prep:prep.close()
        return dict(first=first,repeat=repeat,parent_unvisited=cold,pressure=pressure,preparation=prep.report() if prep else None)
    with ThreadPoolExecutor(max_workers=4) as pool:reads=list(pool.map(suffix,sessions))
    suffix_ns=time.perf_counter_ns()-suffix_started
    mark('suffix-complete')
    if getattr(args,'source_cache',None):args.source_cache.reclaim('parallel-suffix')
    controller_reclaim=trim_controller()
    time.sleep(3)
    guest=[s.call('observe',file=file) for s in sessions]
    paths={str(p) for p in [*backing,*work.rglob('*.data'),*work.rglob('*.index'),*work.rglob('*.qcow2'),work/'memory/ram.state'] if p.is_file()}
    if getattr(parent,'catalog_input_path',None):paths.add(str(parent.catalog_input_path))
    request=work/'pfns.json';save(request,dict(processes=processes(sessions),backing=sorted(paths),controller_pid=os.getpid(),backing_roots=[str(work)],compare_source_offsets='all_pairs'))
    measured=run('sh','-c','echo $$ > /sys/fs/cgroup/cgroup.procs; exec python3 "$@"','observer',ROOT/'performance/scripts/memory.py',request,capture_output=True,text=True)
    memory=json.loads(measured.stdout);memory['guest']=guest
    if system=='native':
        if not replay:
            assert memory['qemu_shared_backing_bytes']>=(128 if application else 256)<<20,memory['qemu_shared_backing_bytes']
        for row in memory['source_offset_comparison']:assert row['different_pfn_bytes']==0,row
    if replay:
        verification=[args.replay_validate(s,sessions.index(s)) for s in sessions]
    else:
        for n,s in enumerate(sessions):s.call('mapping-write',file=file,offset=(n+1)*4096,bytes=4096,byte=90+n,sync=True)
        verification=[s.call('mapping-verify',file=file) for s in sessions]
    if application:
        for s in sessions:s.call('agent-teardown')
    return dict(pipeline='single' if single else 'legacy',seal_calls=1 if single else 2,
        start_ns=prepare_started,ready_at_ns=suffix_started,suffix_completed_ns=suffix_started+suffix_ns,
        save_breakdown=save_breakdown,memory_save=record,catalog_snapshot=catalog_snapshot,controller_reclaim=controller_reclaim,prefix=prefix,checkpoint=cp,save_ns=save_ns,snapshot_bytes=record['snapshot_bytes'],restore_group_ns=restore_ns,complete_ready_ns=complete_ready_ns,
        source_preparation=source_preparation,restores=restores,reads=reads,suffix_ns=suffix_ns,stagger_ms=getattr(args,'stagger_ms',0),memory=memory,isolation=verification,
        remaining_after_inference_ns={str(seconds):max(0,complete_ready_ns-int(seconds*1e9)) for seconds in (0.5,1,2,5)})
