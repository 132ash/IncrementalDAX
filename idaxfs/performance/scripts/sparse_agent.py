#!/usr/bin/env python3
"""Paired frozen Agent replay, complete VM branches, and cgroup pressure."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import copy
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import fcntl
from native_stages import ROOT, Session, durable, cold_fixture
from native_e1 import Guest, Native, OverlayBD, run, save, cpu
from native_e2 import check_kernel, close_runtime, qemu_counters
from native_memory import save_memory, restore_memory
from native import NativeBindings
from metrics import daemon_pid

CPU_PARTITIONS = [[0,2,4,6],[1,3,5,7],[8,10,12,14],[9,11,13,15]]
CONTROL_CPUS = list(range(16,24))


def stamp():
    return time.perf_counter_ns()


def process_io(pid):
    return {key:int(value) for key,value in (line.split(':',1)
        for line in Path(f'/proc/{pid}/io').read_text().splitlines())}


def pin(session, number):
    for item in session.guest.vm.qmp.execute('query-cpus-fast'):
        os.sched_setaffinity(item['thread-id'], {CPU_PARTITIONS[number][item['cpu-index']]})
    tids = {item['thread-id'] for item in session.guest.vm.qmp.execute('query-cpus-fast')}
    for task in Path(f'/proc/{session.guest.vm.process.pid}/task').iterdir():
        if int(task.name) not in tids:
            os.sched_setaffinity(int(task.name), CONTROL_CPUS)
    pid = session.backend.pid if session.system=='native' else daemon_pid(session.backend.process.pid,'uvm-ublk-daemon')
    for task in Path(f'/proc/{pid}/task').iterdir():
        os.sched_setaffinity(int(task.name), CONTROL_CPUS)


def processes(sessions):
    result=[]
    for session in list(sessions):
        guest,backend=session.guest,session.backend
        if guest and guest.vm.process.poll() is None:
            result.append(dict(pid=guest.vm.process.pid,role='qemu'))
        if backend:
            try:
                pid=backend.pid if session.system=='native' else daemon_pid(backend.process.pid,'uvm-ublk-daemon')
            except (FileNotFoundError,ProcessLookupError):
                continue
            if Path(f'/proc/{pid}').exists():
                result.append(dict(pid=pid,role='backend'))
    return result


def launch_records(sessions):
    records=[]
    for item in processes(sessions):
        pid=item['pid']
        records.append(dict(item,command=Path(f'/proc/{pid}/cmdline').read_bytes().decode().rstrip('\0').split('\0'),
            affinity=sorted(os.sched_getaffinity(pid))))
    return records


def host_cpu():
    with open('/proc/stat') as stream:fields=list(map(int,stream.readline().split()[1:]))
    return dict(active_ticks=sum(fields[n] for n in (0,1,2,5,6)),idle_ticks=fields[3],
                iowait_ticks=fields[4],steal_ticks=fields[7],hz=os.sysconf('SC_CLK_TCK'))


class Monitor:
    def __init__(self,path,sessions,output,high=None,memory=False):
        self.path,self.sessions,self.memory=path,sessions,memory
        self.path.mkdir()
        (path/'memory.max').write_text(str(22<<30))
        (path/'memory.swap.max').write_text('0')
        (path/'memory.high').write_text(str(high) if high else 'max')
        (path/'cgroup.procs').write_text(str(os.getpid()))
        self.file=(output/'trend.jsonl').open('w')
        self.rows=[]
        self.event=threading.Event()
        self.error=None
        self.capture()
        self.thread=threading.Thread(target=self.loop,daemon=True)
        self.thread.start()

    def capture(self):
        row=dict(ns=stamp(),current=int((self.path/'memory.current').read_text()),
            stat={k:int(v) for k,v in (line.split() for line in (self.path/'memory.stat').read_text().splitlines())},
            events={k:int(v) for k,v in (line.split() for line in (self.path/'memory.events').read_text().splitlines())},
            psi=(self.path/'memory.pressure').read_text(),
            cpu={k:int(v) for k,v in (line.split() for line in (self.path/'cpu.stat').read_text().splitlines())})
        if (self.path/'io.stat').exists():
            row['io']={fields[0]:{key:int(value) for key,value in (pair.split('=') for pair in fields[1:])}
                for fields in (line.split() for line in (self.path/'io.stat').read_text().splitlines())}
        row['cpu_psi']=(self.path/'cpu.pressure').read_text()
        row['io_psi']=(self.path/'io.pressure').read_text()
        row['host_cpu']=host_cpu()
        if self.memory:
            row['processes']=[]
            for item in processes(self.sessions):
                try:
                    values={k:int(v.split()[0])*1024 for k,v in
                        (line.split(':',1) for line in Path(f'/proc/{item["pid"]}/smaps_rollup').read_text().splitlines()[1:] if ':' in line)}
                    row['processes'].append(dict(item,**values))
                except (FileNotFoundError,ProcessLookupError):
                    pass
        self.rows.append(row)
        self.file.write(json.dumps(row,separators=(',',':'))+'\n')
        self.file.flush()
        return row

    def loop(self):
        while not self.event.is_set():
            try:
                self.capture()
            except BaseException as error:
                self.error=repr(error)
                self.event.set()
            self.event.wait(.1)

    def close(self):
        self.event.set()
        self.thread.join()
        self.file.close()
        (self.path.parent/'cgroup.procs').write_text(str(os.getpid()))
        final=dict(current=int((self.path/'memory.current').read_text()),
            peak=int((self.path/'memory.peak').read_text()),events=(self.path/'memory.events').read_text(),
            stat=(self.path/'memory.stat').read_text(),procs=(self.path/'cgroup.procs').read_text())
        self.path.rmdir()
        return final


def storage(paths):
    files={}
    for path in paths:
        path=Path(path)
        if not path.is_file():
            continue
        st=path.stat()
        key=f'{st.st_dev}:{st.st_ino}'
        if key in files:
            files[key]['paths'].append(str(path))
            continue
        files[key]=dict(paths=[str(path)],logical_bytes=st.st_size,allocated_bytes=st.st_blocks*512,extents=[])
        # Record actual physical extent identity where FIEMAP is supported.
        try:
            with path.open('rb') as stream:
                start=0
                while True:
                    count=256
                    data=bytearray(32+56*count)
                    struct.pack_into('=QQIIII',data,0,start,(1<<64)-1-start,0,0,count,0)
                    fcntl.ioctl(stream,0xc020660b,data,True)
                    mapped=struct.unpack_from('=I',data,20)[0]
                    if not mapped:
                        break
                    for n in range(mapped):
                        logical,physical,length,_,_,flags,_,_,_=struct.unpack_from('=5Q4I',data,32+n*56)
                        files[key]['extents'].append(dict(logical=logical,physical=physical,length=length,flags=flags))
                    last=files[key]['extents'][-1]
                    if last['flags'] & 1:
                        break
                    start=last['logical']+last['length']
        except OSError as error:
            files[key]['fiemap_errno']=error.errno
    by_device={}
    for key,file in files.items():
        if file['extents']:
            by_device.setdefault(key.split(':')[0],[]).extend((e['physical'],e['physical']+e['length']) for e in file['extents'])
    unique_extents=0
    for ranges in by_device.values():
        end=-1
        for begin,stop in sorted(ranges):
            unique_extents+=max(0,stop-max(begin,end))
            end=max(end,stop)
    return dict(files=files,unique_inode_allocated_bytes=sum(f['allocated_bytes'] for f in files.values()),
        unique_known_extent_bytes=unique_extents,
        no_fiemap_allocated_bytes=sum(f['allocated_bytes'] for f in files.values() if not f['extents']))


def backing_paths(sessions,packed,work):
    return [packed/'base.data',ROOT/'runtime/images/guest-root.ext4',
            *[p for p in work.rglob('*') if p.is_file() and p.suffix in ('.data','.index','.state','.qcow2','.json')]]


def observe(sessions,packed,work,output,label,capture_guest=True):
    active=[s for s in sessions if s.guest]
    request=output/(label+'-memory-request.json')
    save(request,dict(processes=processes(active),backing=list(map(str,backing_paths(active,packed,work))),
        controller_pid=os.getpid(),backing_roots=[str(work)],compare_source_offsets='all_pairs'))
    started=stamp()
    try:
        completed=run('sh','-c','echo $$ > /sys/fs/cgroup/cgroup.procs; exec python3 "$@"',
            'idax-pfn-observer',ROOT/'performance/scripts/memory.py',request,capture_output=True,text=True)
        value=json.loads(completed.stdout)
    except subprocess.CalledProcessError as error:
        (output/(label+'-observer-error.txt')).write_text(error.stderr or '')
        raise RuntimeError(error.stderr) from error
    value['observation_ns']=stamp()-started
    value['guest']=([s.call('agent-counters') if s.guest.vm.qmp.execute('query-status')['status']=='running'
                    else dict(vm_state='paused') for s in active] if capture_guest else [])
    save(output/(label+'-memory.json'),value)
    request.unlink()
    return dict(path=label+'-memory.json',elapsed_ns=value['observation_ns'],
                physical_union_bytes=value['expanded_physical_union_bytes'])


def memory_point(sessions,packed,work,output,label,args,barrier=True):
    if not args.memory:
        return {}
    point_start=stamp()
    now=observe(sessions,packed,work,output,label+'-immediate',capture_guest=barrier)
    started=stamp()
    time.sleep(3)
    later=observe(sessions,packed,work,output,label+'-reported',capture_guest=barrier)
    return dict(immediate=now,reported=later,start_ns=point_start,end_ns=stamp(),
        barrier_ns=stamp()-point_start if barrier else 0,report_window_seconds=3)


def counters(session):
    return session.call('agent-counters')


def segment(session,manifest,name,role,output,args):
    selected=next(s for s in manifest['segments'] if s['name']==name)
    actions=[]
    begin=stamp()
    for action in selected['actions']:
        before=counters(session)
        component_before={p['role']:cpu(p['pid']) for p in processes([session])}
        host_before=qemu_counters(session.guest.vm.process.pid)
        io_before={p['role']:process_io(p['pid']) for p in processes([session])}
        started=stamp()
        value=session.call('agent-action',command=action['command'],timeout_seconds=manifest['timeout_seconds'],diagnostic=args.diagnostic)
        value.update(step=action['step'],command=action['command'],expected_exit=action['expected_exit'],
            expected_exit_matches=value['exit_code']==action['expected_exit'],controller_start_ns=started,controller_end_ns=stamp(),
            counters_before=before,counters_after=counters(session),
            component_cpu_seconds={p['role']:cpu(p['pid'])-component_before[p['role']] for p in processes([session])})
        host_after=qemu_counters(session.guest.vm.process.pid)
        value['host_qemu_delta']={key:host_after[key]-host_before[key] for key in host_before}
        value['component_io']={p['role']:{key:v-io_before[p['role']][key] for key,v in process_io(p['pid']).items()}
            for p in processes([session])}
        trace=value.pop('trace',None)
        if trace is not None:
            import gzip
            with gzip.open(output/f'{role}-{name}-{action["step"]}.strace.gz','wt') as stream:
                stream.write(trace)
        actions.append(value)
        save(output/f'{role}-{name}-actions.json',actions)
        print(manifest['task'],role,name,action['step'],value['exit_code'],round(value['elapsed_ns']/1e6,1),flush=True)
        if value['timeout']:
            raise TimeoutError(dict(task=manifest['task'],segment=name,step=action['step']))
    return dict(name=name,role=role,start_ns=begin,end_ns=stamp(),actions=actions,
                tool_ns=sum(a['elapsed_ns'] for a in actions))


def checkpoint(session,generation):
    started=stamp()
    discovery=session.call('agent-discover') if session.system=='native' else dict(files=[],discovery_ns=0)
    value=session.checkpoint(discovery['files'],generation)
    value['pipeline_pause_ns']=value['pause_ns']
    value.update(discovery=discovery,pause_ns=stamp()-started,discovery_and_pause_ns=stamp()-started)
    return value


def create(work,raw,packed,system,args,index=0,snapshot=None):
    selected=copy.copy(args)
    selected.vcpu_cpus=CPU_PARTITIONS[index]
    selected.control_cpus=selected.backend_cpus=CONTROL_CPUS
    session=Session(work,raw,packed,system,selected,snapshot=snapshot)
    pin(session,index)
    return session


def restore(work,raw,packed,system,args,index,disk,root,record):
    started=stamp()
    child=Session.__new__(Session)
    child.work,child.system,child.packed=work,system,packed
    child.guest=child.backend=None
    child.bindings=None
    child.snapshots=[]
    child.diagnostic=False
    child.trace_freeze=False
    work.mkdir()
    try:
        if system=='native':
            child.backend=Native(work/'active',packed,snapshot=disk,image_bytes=raw.stat().st_size,cpu_affinity=CONTROL_CPUS)
        else:
            source=work/'source'
            source.mkdir()
            shutil.copyfile(disk,source/'image.json')
            child.backend=OverlayBD(work,raw,packed=source,binary=args.baseline,cpu_affinity=CONTROL_CPUS)
        child.guest=Guest(work/'vm',child.backend.device,profile=args.profile,script='native_checkpoint_guest.py',
            shared_device=system=='native',reporting=True,deferred=True,root_snapshot=root,external_sources=True,
            reporting_order=0,expedited_rcu=True,file_thp=True,aperture_bytes=args.aperture_bytes,
            vcpu_cpus=CPU_PARTITIONS[index],control_cpus=CONTROL_CPUS)
        pin(child,index)
        if getattr(args,'source_trace',False) and system=='native':
            from native_mapping_trace import Trace
            child.source_trace=Trace(child.guest,record['source_geometry'],args.source_trace_dir,f'child{index}-source',buffer_kb=8192)
        setup=stamp()-started
        restored=restore_memory(child.guest,record)
        child.call('thaw')
        child.bindings=NativeBindings(child.backend,child.guest) if system=='native' else None
        if child.bindings:
            child.bindings.manager._refresh()
        if system!='native':
            child.snapshots=[Path(p['file']) for p in json.loads(disk.read_text())['lowers'][1:]]
        return child,dict(setup_ns=setup,restore=restored,through_thaw_ns=stamp()-started,start_ns=started,end_ns=stamp(),
            launch_commands=launch_records([child]))
    except BaseException:
        try:
            if getattr(child,'source_trace',None):child.source_trace.close()
        finally:child.close()
        raise


def close_session(session,drain_sources=True):
    started=stamp()
    session.call('agent-teardown')
    torn_down=stamp()
    stopped=session.call('stop',native_stats=True,retire_timeout=120,retire_diagnostic=True,
        drain_sources=drain_sources,retire_trace=drain_sources and getattr(session,'diagnostic',False))
    trace=stopped.pop('retire_trace',None)
    if trace:
        import gzip
        with gzip.open(session.trace_output/(session.work.name+'-retire.trace.gz'),'wt') as stream:stream.write(trace)
    session.guest.vm.wait('CMP_GUEST_PASS')
    check_kernel(session.guest)
    if getattr(session,'source_trace',None):
        stopped['source_trace']=session.source_trace.close()
        session.source_trace=None
    identities=processes([session])
    qemu_pid=session.guest.vm.process.pid
    if not any(item['role']=='qemu' for item in identities):identities.append(dict(pid=qemu_pid,role='qemu'))
    device=session.backend.device
    close_started=stamp()
    session.close()
    stopped['host_exit']=dict(processes=[dict(item,gone=not Path(f'/proc/{item["pid"]}').exists()) for item in identities],
        device=str(device),device_gone=not Path(device).exists())
    stopped['exit_timing']=dict(teardown_ns=torn_down-started,guest_stop_ns=close_started-torn_down,
        host_close_ns=stamp()-close_started,total_ns=stamp()-started)
    if not all(item['gone'] for item in stopped['host_exit']['processes']) or not stopped['host_exit']['device_gone']:
        raise RuntimeError(dict(incomplete_exit=stopped['host_exit']))
    session.guest=session.backend=None
    return stopped


def run_sample(task,system,pair,args,manifest,fixture,output,high=None):
    label=f'{args.scenario}-{task}-{pair}-{system}'+('-memory' if args.memory else '')
    result_dir=output/label
    result_dir.mkdir()
    work=Path(tempfile.mkdtemp(prefix='agent-',dir=ROOT/'runtime'))
    sessions=[]
    monitor=None
    result=dict(task=task,system=system,pair=pair,scenario=args.scenario,memory_observation=args.memory,
        label=label,segments=[],checkpoints=[],memory_points={},restores=[],branches=[])
    raw,packed=Path(fixture['raw']),Path(fixture['packed'])
    args.source_trace_dir=result_dir
    try:
        monitor=Monitor(Path('/sys/fs/cgroup')/label,sessions,result_dir,high,args.memory)
        result['initial_cache']=cold_fixture(packed)
        begin=stamp()
        result['start_ns']=begin
        parent=create(work/'parent',raw,packed,system,args)
        parent.trace_output=result_dir
        sessions.append(parent)
        result['launch_commands']=launch_records(sessions)
        setup=parent.call('agent-setup',env=fixture['env'],baseline=manifest['baseline'],discover=system=='native',diagnostic=args.diagnostic)
        result['setup']=setup
        if args.diagnostic and system=='native':
            parent.call('profile',enabled=True)
        result['initial_install']=parent.initial(setup['candidates']['files'])
        if getattr(args,'source_trace',False) and system=='native':
            from native_mapping_trace import Trace
            source_geometry=parent.call('mapping-geometry')
            parent.source_trace=Trace(parent.guest,source_geometry,result_dir,'parent-source',buffer_kb=8192)
        result['ready_ns']=stamp()
        result['memory_points']['ready']=memory_point(sessions,packed,work,result_dir,'ready',args)
        main=manifest['rollouts']['backbone']
        for index,name in enumerate(main[:2]):
            result['segments'].append(segment(parent,manifest,name,'parent',result_dir,args))
        result['memory_points']['investigated']=memory_point(sessions,packed,work,result_dir,'investigated',args)
        if args.scenario=='A':
            cp=checkpoint(parent,1)
            result['checkpoints'].append(cp)
            save(result_dir/'progress.json',result)
            for name in main[2:4]:
                result['segments'].append(segment(parent,manifest,name,'parent',result_dir,args))
            result['memory_points']['verified']=memory_point(sessions,packed,work,result_dir,'verified',args)
            cp=checkpoint(parent,2)
            result['checkpoints'].append(cp)
            save(result_dir/'progress.json',result)
            result['memory_points']['checkpoint2']=memory_point(sessions,packed,work,result_dir,'checkpoint2',args)
            result['segments'].append(segment(parent,manifest,main[4],'parent',result_dir,args))
            result['task_end_ns']=stamp()
            result['final_files']=parent.call('agent-files')
            result['memory_points']['finished']=memory_point(sessions,packed,work,result_dir,'finished',args)
            result['storage']=storage(backing_paths(sessions,packed,work))
            save(result_dir/'progress.json',result)
            result['stopped']=[close_session(parent)]
            checks=[]
            for index,cp in enumerate(result['checkpoints']):
                reopened=create(work/f'check{index}',raw,packed,system,args,snapshot=Path(cp['snapshot']))
                sessions.append(reopened)
                checks.append(reopened.call('agent-files',baseline=setup['baseline']))
                reopened.stop()
                reopened.close()
                reopened.guest=reopened.backend=None
            result['snapshot_checks']=checks
        else:
            result['prefix_end_ns']=stamp()
            saved_start=stamp()
            prefix_checkpoint=checkpoint(parent,1)
            result['checkpoints'].append(prefix_checkpoint)
            parent.call('unmount-host')
            parent.call('freeze')
            durable_result=prefix_checkpoint['native']
            disk=Path(prefix_checkpoint['snapshot'])
            disk_saved=stamp()
            record=save_memory(parent.guest,work/'memory',backing_paths(sessions,packed,work))
            if getattr(args,'source_trace',False) and system=='native':
                record['source_geometry']=source_geometry
            root=work/'root.qcow2'
            run('cp','--reflink=auto',parent.work/'vm/main.qcow2',root)
            with root.open('rb') as stream:
                os.fsync(stream.fileno())
            directory_fd=os.open(work,os.O_RDONLY|os.O_DIRECTORY)
            try: os.fsync(directory_fd)
            finally: os.close(directory_fd)
            record.update(root=str(root),filesystem_config=str(disk))
            durable(work/'memory/memory.json',record)
            result['save']=dict(start_ns=saved_start,end_ns=stamp(),total_ns=stamp()-saved_start,
                disk_ns=disk_saved-saved_start,durable=durable_result,record=record)
            result['memory_points']['saved']=memory_point(sessions,packed,work,result_dir,'saved',args)
            # Start all restore requests together; each has a fixed CPU partition.
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures=[pool.submit(restore,work/f'child{i}',raw,packed,system,args,i,disk,root,record) for i in range(1,4)]
                for future in futures:
                    child,value=future.result()
                    sessions.append(child)
                    result['restores'].append(value)
            parent.guest.vm.qmp.execute('cont')
            parent.call('thaw')
            result['all_ready_ns']=stamp()
            result['memory_points']['all-ready']=memory_point(sessions,packed,work,result_dir,'all-ready',args)
            barrier=threading.Barrier(4,action=lambda: result.update(suffix_release_ns=stamp()))
            def suffix(index,session):
                barrier.wait()
                role='parent' if not index else f'early_{index}'
                names=main[2:] if not index else manifest['rollouts'][role][2:]
                started=stamp()
                steps=[segment(session,manifest,name,role,result_dir,args) for name in names]
                completed=stamp()
                files=session.call('agent-files')
                cp=checkpoint(session,2)
                stopped=close_session(session,drain_sources=False)
                return dict(role=role,start_ns=started,tools_end_ns=completed,end_ns=stamp(),segments=steps,
                    final_files=files,checkpoint=cp,stopped=stopped)
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures=[pool.submit(suffix,n,s) for n,s in enumerate(sessions)]
                remaining=list(futures)
                while remaining:
                    done=[f for f in remaining if f.done()]
                    for future in done:
                        result['branches'].append(future.result())
                        remaining.remove(future)
                    if args.memory and len(remaining)>1 and 'suffix-active' not in result['memory_points']:
                        result['memory_points']['suffix-active']=memory_point(sessions,packed,work,result_dir,'suffix-active',args,barrier=False)
                    if args.memory and len(remaining)==1 and 'one-left' not in result['memory_points']:
                        result['memory_points']['one-left']=memory_point(sessions,packed,work,result_dir,'one-left',args,barrier=False)
                    if remaining:
                        time.sleep(.1)
            result['task_end_ns']=max(branch['end_ns'] for branch in result['branches'])
            result['memory_points']['all-exited']=memory_point(sessions,packed,work,result_dir,'all-exited',args)
            result['storage']=storage(backing_paths(sessions,packed,work))
            checks=[]
            for index,branch in enumerate(result['branches']):
                reopened=create(work/f'check{index}',raw,packed,system,args,snapshot=Path(branch['checkpoint']['snapshot']))
                sessions.append(reopened)
                verified=reopened.call('agent-verify',files=branch['final_files'])
                files=reopened.call('agent-files',baseline=setup['baseline'])
                if files != branch['final_files']:
                    raise RuntimeError('branch snapshot file set differs: '+branch['role'])
                checks.append(dict(role=branch['role'],verification=verified,files=files))
                reopened.stop()
                reopened.close()
                reopened.guest=reopened.backend=None
            result['snapshot_checks']=checks
        if monitor.error:
            raise RuntimeError(dict(monitor_error=monitor.error))
        result['end_ns']=stamp()
        result['end_to_end_ns']=result['task_end_ns']-begin
        result['peak_cgroup_bytes']=max(row['current'] for row in monitor.rows if begin<=row['ns']<=result['task_end_ns'])
        barriers=[(point['start_ns'],min(point['end_ns'],result['task_end_ns']))
            for point in result['memory_points'].values() if point.get('barrier_ns') and point['start_ns']<result['task_end_ns']]
        integral=total_integral=0
        for a,b in zip(monitor.rows,monitor.rows[1:]):
            left,right=max(begin,a['ns']),min(result['task_end_ns'],b['ns'])
            if right<=left: continue
            removed=sum(max(0,min(right,end)-max(left,start)) for start,end in barriers)
            total_integral+=(right-left)*a['current']/(1e9*(1<<20))
            integral+=(right-left-removed)*a['current']/(1e9*(1<<20))
        result['memory_integral_mib_s']=integral
        result['memory_integral_with_observation_mib_s']=total_integral
        result['observation_barriers_ns']=sum(end-start for start,end in barriers)
        result['business_wall_without_observation_ns']=result['end_to_end_ns']-result['observation_barriers_ns']
        save(result_dir/'sample.json',result)
        print(label,'complete',round(result['end_to_end_ns']/1e9,3),flush=True)
        return result
    except BaseException as error:
        save(result_dir/'error.json',dict(type=type(error).__name__,error=str(error)))
        for n,session in enumerate(sessions):
            if session.guest:
                shutil.copyfile(session.guest.vm.log,result_dir/f'error-vm{n}.log')
        raise
    finally:
        trace_errors=[]
        for session in sessions:
            if getattr(session,'source_trace',None):
                try:session.source_trace.close()
                except BaseException as error:trace_errors.append(repr(error))
                finally:session.source_trace=None
        if trace_errors:save(result_dir/'trace-cleanup-errors.json',trace_errors)
        release=None
        if (args.diagnostic or getattr(args,'source_trace',False)) and work.exists() and (result_dir/'sample.json').exists():
            run('sync','-f',work)
            allocated={}
            for path in work.rglob('*'):
                if path.is_file():
                    info=path.stat()
                    allocated.setdefault((info.st_dev,info.st_ino),info.st_blocks*512)
            stat=os.statvfs(work)
            release=dict(start_ns=stamp(),private_inode_allocated_bytes=sum(allocated.values()),
                filesystem_free_before=stat.f_bfree*stat.f_frsize)
        close_runtime(work,result_dir,label,[s.guest for s in sessions if s.guest],
            [s.backend for s in sessions if s.backend])
        if release:
            run('sync','-f',ROOT/'runtime')
            stat=os.statvfs(ROOT/'runtime')
            release.update(filesystem_free_after=stat.f_bfree*stat.f_frsize,elapsed_ns=stamp()-release['start_ns'])
            release['released_filesystem_bytes']=release['filesystem_free_after']-release['filesystem_free_before']
            save(result_dir/'snapshot-release.json',release)
        if monitor:
            save(result_dir/'cgroup-final.json',monitor.close())
        save(result_dir/'cleanup.json',dict(runtime_removed=not work.exists()))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario',choices=['A','B','C'],required=True)
    parser.add_argument('--tasks',nargs='+',default=['prettier-6604','sphinx-7590','xarray-6992'])
    parser.add_argument('--systems',nargs='+',choices=['native','overlaybd'],default=['native','overlaybd'])
    parser.add_argument('--rounds',type=int,default=3)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--inputs',type=Path,required=True)
    parser.add_argument('--fixtures',type=Path,required=True)
    parser.add_argument('--memory',action='store_true')
    parser.add_argument('--diagnostic',action='store_true')
    parser.add_argument('--source-trace',action='store_true')
    parser.add_argument('--memory-high',type=int)
    args=parser.parse_args()
    args.profile='basic'
    args.stage='vm'
    args.reporting_order=0
    args.expedited_rcu=True
    args.file_thp=True
    args.aperture_bytes=32<<30
    args.baseline=ROOT/'build/agentenv-durable-target/release/uvm-ublk-daemon'
    if args.scenario!='A':
        args.tasks=['xarray-6992']
    args.output=args.output.resolve()
    args.output.mkdir(parents=True,exist_ok=False)
    os.sched_setaffinity(0,CONTROL_CPUS)
    group=Path('/sys/fs/cgroup')
    if not (group/'cgroup.controllers').exists():
        run('mount','-t','cgroup2','none',group)
    controllers=(group/'cgroup.controllers').read_text().split()
    (group/'cgroup.subtree_control').write_text('+memory'+(' +io' if 'io' in controllers else ''))
    if args.scenario=='C' and not args.memory_high:
        parser.error('C needs the frozen B-derived memory.high')
    save(args.output/'config.json',dict(scenario=args.scenario,tasks=args.tasks,rounds=args.rounds,systems=args.systems,
        memory=args.memory,diagnostic=args.diagnostic,memory_high=args.memory_high,memory_max=22<<30,swap_max=0,
        source_trace=args.source_trace,source_trace_buffer_kb=8192 if args.source_trace else None,
        branch_exit='unmount task root; close QEMU and backend; verify process/device removal',
        a_exit_validation='drain source/device descriptors after the last-tool endpoint',
        vcpus=4,ram_mib=3072,vcpu_partitions=CPU_PARTITIONS,control_cpus=CONTROL_CPUS,
        aperture_bytes=args.aperture_bytes,share_threshold_bytes=128<<10,file_thp=True,reporting_order=0,
        mount_options='noatime',rcu_expedited=True,host_kernel=os.uname().release,
        content_check='direct bytes; no content digest pass',sampling_ms=100))
    samples=[]
    for task in args.tasks:
        manifest=json.loads((args.inputs/(task+'.json')).read_text())
        fixture=json.loads((args.fixtures/task/'fixture.json').read_text())
        for pair in range(1,args.rounds+1):
            for system in args.systems if pair%2 else reversed(args.systems):
                label=f'{args.scenario}-{task}-{pair}-{system}'+('-memory' if args.memory else '')
                child=os.fork()
                if not child:
                    try:
                        result=run_sample(task,system,pair,args,manifest,fixture,args.output,args.memory_high)
                        index={key:result[key] for key in ('label','task','system','pair','scenario',
                            'end_to_end_ns','peak_cgroup_bytes','memory_observation','memory_integral_mib_s',
                            'observation_barriers_ns')}
                        index['sample']=label+'/sample.json'
                        save(args.output/label/'index.json',index)
                    except BaseException:
                        import traceback
                        traceback.print_exc()
                        os._exit(1)
                    os._exit(0)
                _,status=os.waitpid(child,0)
                if status:
                    raise RuntimeError(dict(sample=label,worker_status=status))
                samples.append(json.loads((args.output/label/'index.json').read_text()))
                save(args.output/'samples.json',samples)


if __name__=='__main__':
    main()
