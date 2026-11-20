#!/usr/bin/env python3
"""E1-E4 paired native mapping measurements; byte checks and owned cleanup."""
import argparse
import copy
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from native_stages import ROOT, Session, cold_fixture, observe, durable
from native_e1 import Guest, Native, OverlayBD, run, save
from native_e2 import close_runtime
from native_memory import save_memory, restore_memory


def prepare(work):
    tree = work/'tree'
    tree.mkdir()
    for name,size in [('shared',256<<20),('small',4<<20),('large',1<<30)]:
        with (tree/name).open('wb') as stream:
            for _ in range(size>>20): stream.write(b'Q'*(1<<20))
    raw = work/'base.ext4'
    with raw.open('wb') as stream: stream.truncate(2<<30)
    run('mkfs.ext4','-q','-F','-b','4096','-E','lazy_itable_init=0,lazy_journal_init=0','-d',tree,raw)
    packed = work/'packed'
    run(ROOT/'target/release/comparison-overlaybd-fixture','pack',raw,packed)
    (packed/'base.data').chmod(0o444)
    shutil.rmtree(tree)
    return raw,packed


def settings(args, mode):
    selected = copy.copy(args)
    selected.mapping_enabled = mode.startswith('n1')
    selected.native_binary = ROOT/'build/native-mapping-n0/idax-overlaybd' if mode=='n0' else None
    selected.kernel_path = ROOT/'build/native-mapping-n0/bzImage' if mode=='n0' else None
    selected.qemu_path = ROOT/'build/native-mapping-n0/qemu-system-x86_64' if mode=='n0' else None
    selected.file_thp = args.file_thp and mode=='n1'
    selected.stage = 'vm' if args.stage=='e2' else args.stage
    return selected


def counters(session, mode, file='shared'):
    if not mode.startswith('n1'): return {}
    return dict(guest=session.call('mapping-counters',file=file),
        qemu=session.guest.vm.qmp.execute('x-idax-query-mapping'))


def e1(sessions, mode, output, label):
    s = sessions[0]
    if s.trace and mode!='overlaybd': s.call('profile',enabled=True)
    initial = s.initial(['shared'])
    s.call('mapping-open',file='shared')
    for alias in range(2): s.call('mapping-scan',file='shared',alias=alias)
    s.call('read',file='small')
    rounds = []
    for generation,size in enumerate([4<<20,256<<20],1):
        write = s.call('mapping-write',file='shared',bytes=size,byte=81+generation,profile=s.trace and mode!='overlaybd')
        traces={}
        if getattr(s,'trace',False):
            from native_mapping_trace import Trace
            geometry=s.call('mapping-geometry')
            trace=Trace(s.guest,geometry,output,f'{label}-g{generation}-checkpoint-trace')
        cp = s.checkpoint(['shared','small'],generation)
        if getattr(s,'trace',False):
            traces['checkpoint']=trace.close()
            trace=Trace(s.guest,geometry,output,f'{label}-g{generation}-first-trace')
        first = s.call('mapping-scan',file='shared')
        if getattr(s,'trace',False): traces['first']=trace.close()
        repeat = s.call('mapping-scan',file='shared')
        alias = s.call('mapping-scan',file='shared',alias=1)
        stats = counters(s,mode)
        verification = s.call('mapping-verify',file='shared')
        s.call('verify',file='small')
        rounds.append(dict(modified_bytes=size,write=write,checkpoint=cp,first=first,repeat=repeat,
            alias=alias,checkpoint_revisit_ns=cp['pause_ns']+first['elapsed_ns'],
            counters=stats,verification=verification,traces=traces))
    return dict(initial=initial,rounds=rounds)


def e2(sessions, mode, output, label, raw, packed, work, args):
    parent = sessions[0]
    geometry=parent.call('mapping-geometry') if mode!='overlaybd' else {}
    initial = parent.initial(['shared'])
    parent.call('mapping-open',file='shared')
    for alias in range(2): parent.call('mapping-scan',file='shared',alias=alias)
    parent.call('mapping-write',file='shared',bytes=4<<20,byte=82)
    cp = parent.checkpoint(['shared'],1)
    parent.call('mapping-scan',file='shared')
    parent.call('unmount-host')
    parent.call('freeze')
    if mode != 'overlaybd':
        disk = Path(parent.backend.call('checkpoint')['snapshot_config'])
    else:
        parent.backend.checkpoint(2)
        disk = work/'disk.json'
        lowers = [packed/'base.data',parent.work/'sealed-1.data',parent.work/'sealed-2.data']
        for p in lowers:
            with p.open('rb') as stream: os.fsync(stream.fileno())
        durable(disk,dict(lowers=[dict(file=str(p)) for p in lowers],upper={}))
    time.sleep(3)
    backing = [packed/'base.data',*parent.work.rglob('*.data')]
    record = save_memory(parent.guest,work/'memory',backing)
    root = work/'root.qcow2'
    run('cp','--reflink=auto',parent.work/'vm/main.qcow2',root)
    restores = []
    for n in range(2):
        started = time.perf_counter_ns()
        child = Session.__new__(Session)
        child.work,child.system,child.packed = work/f'child{n}',parent.system,packed
        child.work.mkdir()
        child.guest = child.backend = child.bindings = None
        child.snapshots = []
        sessions.append(child)
        if mode!='overlaybd':
            child.backend = Native(child.work/'active',packed,snapshot=disk,image_bytes=raw.stat().st_size,binary=args.native_binary)
        else:
            source = child.work/'source'
            source.mkdir()
            shutil.copyfile(disk,source/'image.json')
            child.backend = OverlayBD(child.work,raw,packed=source,binary=args.baseline,cpu_affinity=[10,12])
        child.guest = Guest(child.work/'vm',child.backend.device,profile=args.profile,
            script='native_checkpoint_guest.py',shared_device=mode!='overlaybd',reporting=True,
            deferred=True,root_snapshot=root,external_sources=True,reporting_order=args.reporting_order,
            qemu_path=args.qemu_path,kernel_path=args.kernel_path,mapping_enabled=args.mapping_enabled,
            file_thp=args.file_thp,expedited_rcu=args.expedited_rcu)
        setup_ns = time.perf_counter_ns()-started
        trace=None
        if args.trace and mode!='overlaybd':
            from native_mapping_trace import Trace
            trace=Trace(child.guest,geometry,output,f'{label}-child{n}-restore-trace')
        restore = restore_memory(child.guest,record)
        restore_trace=trace.close() if trace else {}
        if trace: trace=Trace(child.guest,geometry,output,f'{label}-child{n}-first-trace')
        thaw = child.call('thaw')
        first = child.call('mapping-scan',file='shared')
        first_trace=trace.close() if trace else {}
        repeat = child.call('mapping-scan',file='shared')
        stats = counters(child,mode)
        verification = child.call('mapping-verify',file='shared')
        restores.append(dict(setup_ns=setup_ns,restore=restore,thaw=thaw,first=first,repeat=repeat,
            restore_first_ns=restore['total_ns']+thaw['elapsed_ns']+first['elapsed_ns'],
            counters=stats,verification=verification,traces=dict(restore=restore_trace,first=first_trace)))
    parent.guest.vm.qmp.execute('cont')
    parent.call('thaw')
    request = work/'pfns.json'
    save(request,dict(processes=[dict(pid=s.guest.vm.process.pid,role='qemu') for s in sessions[1:]],
        backing=list(map(str,backing)),compare_source_offsets=True))
    pfns = json.loads(run('sudo','-n','python3',ROOT/'performance/scripts/memory.py',request,
        capture_output=True,text=True).stdout)['source_offset_comparison']
    if mode!='overlaybd':
        assert pfns['equal_pfn_bytes'] >= 256<<20 and pfns['different_pfn_bytes']==0,pfns
    for n,s in enumerate(sessions):
        s.call('mapping-write',file='shared',offset=(n+1)*4096,bytes=4096,byte=90+n,sync=True)
    for s in sessions: s.call('mapping-verify',file='shared')
    return dict(initial=initial,checkpoint=cp,memory=record,restores=restores,pfns=pfns,
        save_restore_first_ns=record['save_ns']+restores[0]['restore_first_ns'],isolation=True)


def e3_one(s, mode, fragment, output, label):
    file = 'large' if fragment=='sparse' else 'shared'
    from prepare import cached_bytes
    s.call('mapping-ready')
    cache_before=cached_bytes(s.packed/'base.data')
    started = time.perf_counter_ns()
    initial = s.initial([file])
    s.call('mapping-open',file=file,aliases=1)
    pages = [(n*65537+37) % (1<<18) for n in range(4096)] if fragment=='sparse' else None
    trace=None
    if s.trace and mode!='overlaybd':
        from native_mapping_trace import Trace
        trace=Trace(s.guest,s.call('mapping-geometry'),output,label+'-cold-trace')
    first = s.call('mapping-scan',file=file,**({'pages':pages} if pages else {}))
    total = time.perf_counter_ns()-started
    traces={'cold':trace.close()} if trace else {}
    repeat = s.call('mapping-scan',file=file,**({'pages':pages} if pages else {}))
    stats = counters(s,mode,file)
    cache_after=cached_bytes(s.packed/'base.data')
    retained={}
    if s.trace and mode.startswith('n1') and fragment=='mapping-cold':
        s.guest.vm.qmp.execute('x-idax-drop-mappings')
        trace=Trace(s.guest,s.call('mapping-geometry'),output,label+'-retained-trace')
        retained=s.call('mapping-scan',file=file)
        traces['retained']=trace.close()
    # The sequential read and complete byte comparison are functional checks.
    read = s.call('read',file=file)
    verification = s.call('mapping-verify',file=file)
    return dict(fragment=fragment,initial=initial,first=first,repeat=repeat,total_ns=total,
        counters=stats,read=read,verification=verification,traces=traces,retained_pte=retained,
        cache_before_bytes=cache_before,cache_after_bytes=cache_after,
        additional_cache_bytes=cache_after-cache_before)


def e4(sessions, mode, output, label):
    traces=[]
    for n,s in enumerate(sessions):
        s.initial(['large'])
        s.call('mapping-open',file='large',aliases=2)
        trace=None
        if s.trace and mode!='overlaybd':
            from native_mapping_trace import Trace
            trace=Trace(s.guest,s.call('mapping-geometry'),output,f'{label}-vm{n}-shared-trace')
        s.call('mapping-scan',file='large')
        if trace: traces.append(trace.close())
    points = []
    def point(name):
        stats = [counters(s,mode,'large') for s in sessions]
        memory = observe(sessions,output,label+'-'+name,'large')
        points.append(dict(name=name,counters=stats,memory_bytes=memory['expanded_physical_union_bytes']))
    point('shared')
    offsets = [n*100*4096 for n in range((1<<18)//100)]
    for n,s in enumerate(sessions):
        s.call('mapping-write',file='large',offsets=offsets,bytes=4096,byte=83+n)
    point('one-percent')
    checkpoints=[]
    for generation in range(1,9):
        if generation>1:
            for n,s in enumerate(sessions):
                s.call('mapping-write',file='large',offset=8<<20,bytes=4<<20,byte=90+n+generation)
        checkpoints.append([s.checkpoint(['large'],generation) for s in sessions])
        for s in sessions:
            s.call('mapping-scan',file='large')
            s.call('mapping-verify',file='large')
        if generation in (1,4,8): point('g'+str(generation))
    return dict(points=points,checkpoints=checkpoints,generations=8,active_versions=2,traces=traces)


def sample(work, output, raw, packed, mode, pair, args, fragment=None):
    work.mkdir()
    sessions=[]
    label=f'{args.stage}-{pair}-{mode}'+('-'+fragment if fragment else '')
    try:
        selected=settings(args,mode)
        for n in range(2 if args.stage=='e4' else 1):
            sessions.append(Session(work/f'v{n}',raw,packed,'native' if mode!='overlaybd' else mode,selected))
            sessions[-1].trace=args.trace
        if args.stage=='e1': result=e1(sessions,mode,output,label)
        elif args.stage=='e2': result=e2(sessions,mode,output,label,raw,packed,work,selected)
        elif args.stage=='e3': result=e3_one(sessions[0],mode,fragment,output,label)
        else: result=e4(sessions,mode,output,label)
        result.update(mode=mode,pair=pair,stage=args.stage,boot=[getattr(s.guest,'ready',None) for s in sessions],stopped=[s.stop() for s in sessions])
        for stopped in result['stopped']:
            if 'mapping' in stopped:
                assert all(stopped['mapping'][key]==0 for key in ('ranges','range_bytes','source_bytes')),stopped
        save(output/(label+'.json'),result)
        print(label+' complete',flush=True)
        return result
    finally:
        pids=[s.guest.vm.process.pid for s in sessions if s.guest]
        devices=[str(s.backend.device) for s in sessions if s.backend]
        close_runtime(work,output,label,[s.guest for s in sessions if s.guest],
            [s.backend for s in sessions if s.backend])
        residue=dict(qemu_pids_alive=[pid for pid in pids if Path(f'/proc/{pid}').exists()],
            devices_remaining=[device for device in devices if Path(device).exists()],
            runtime_removed=not work.exists())
        save(output/(label+'-exit.json'),residue)
        assert not residue['qemu_pids_alive'] and not residue['devices_remaining'],residue


def write_samples_csv(output, samples, stage):
    with (output/'samples.csv').open('w') as stream:
        writer=csv.writer(stream,lineterminator="\n")
        if stage=='e4':
            writer.writerow(['pair','mode','point','vm','deployment_bytes','range_bytes','source_bytes','xarray_bytes'])
            for result in samples:
                for point in result['points']:
                    for n,counter in enumerate(point['counters']):
                        guest=counter.get('guest',{})
                        writer.writerow([result['pair'],result['mode'],point['name'],n,point['memory_bytes'],
                            guest.get('file',{}).get('range_bytes',''),guest.get('device',{}).get('source_bytes',''),
                            guest.get('file',{}).get('xarray_bytes','')])
        else:
            writer.writerow(['pair','mode','stage','fragment','phase','first_ms','repeat_ms','total_ms','guest_minor_faults'])
            for result in samples:
                phases=result.get('rounds',result.get('restores',[result]))
                for n,row in enumerate(phases):
                    if 'first' not in row: continue
                    writer.writerow([result['pair'],result['mode'],stage,result.get('fragment',''),n+1,
                        row['first']['elapsed_ns']/1e6,row['repeat']['elapsed_ns']/1e6,
                        row.get('checkpoint_revisit_ns',row.get('restore_first_ns',row.get('total_ns',0)))/1e6,
                        row['first']['minor_faults']])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage',choices=['e1','e2','e3','e4'],required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--rounds',type=int,default=3)
    parser.add_argument('--modes',nargs='+',choices=['n0','n1-4k','n1','overlaybd'],default=['n0','n1'])
    parser.add_argument('--profile',default='basic')
    parser.add_argument('--file-thp',action='store_true')
    parser.add_argument('--trace',action='store_true')
    parser.add_argument('--baseline',type=Path,default=ROOT/'build/agentenv-durable-target/release/uvm-ublk-daemon')
    parser.add_argument('--fragment',choices=['mapping-cold','body-cold','sparse'])
    args=parser.parse_args()
    args.reporting_order=0
    args.expedited_rcu=True
    args.mount_options='noatime'
    args.diagnostic=False
    args.io_threads=0
    args.disable_thp=False
    output=args.output.resolve()
    output.mkdir(parents=True,exist_ok=False)
    work=Path(tempfile.mkdtemp(prefix='nm-',dir=ROOT/'runtime'))
    ksm_path=Path('/sys/kernel/mm/ksm/run')
    ksm=ksm_path.read_text() if ksm_path.exists() else 'not-built'
    configuration=dict(stage=args.stage,modes=args.modes,rounds=args.rounds,profile=args.profile,
        vcpus=4,ram_mib=3072,vcpu_cpus=[2,4,6,8],backend_cpus=[10,12],qemu_cpus=[14,16],
        host_kernel=os.uname().release,guest_kernel=str(ROOT/f'build/kernel-{args.profile}/arch/x86/boot/bzImage'),
        n0=str(ROOT/'build/native-mapping-n0'),qemu=str(ROOT/'build/qemu/qemu-system-x86_64'),
        backend=str(ROOT/'target/release/idax-overlaybd'),overlaybd=str(args.baseline),
        mount=args.mount_options,rcu_expedited=True,free_page_reporting_order=0,report_wait_seconds=3,
        governor=(Path('/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor').read_text().strip()
            if Path('/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor').exists()
            else 'outer-host:'+os.environ['IDAX_HOST_GOVERNOR']),
        file_thp=args.file_thp,tracing=args.trace,window_bytes=[65536,262144,2097152],random_window_bytes=4096,
        queue_budget_bytes=16<<20,ksm_during=0,access='volatile byte load per 4 KiB page; byte comparison after timing',
        boundaries='checkpoint stop-write through thaw; restore binding/load/prefault/cont/thaw; cold resolve through scan',
        probe_loading='before timed work, without accessing the workload file',
        fragments=[args.fragment] if args.fragment else ['mapping-cold','body-cold','sparse'])
    save(output/'config.json',configuration)
    samples=[]
    try:
        raw,packed=prepare(work)
        if ksm_path.exists(): run('sudo','-n','tee',ksm_path,input='0\n',text=True,stdout=subprocess.DEVNULL)
        for pair in range(1,args.rounds+1):
            modes=args.modes if pair%2 else list(reversed(args.modes))
            for fragment in (configuration['fragments'] if args.stage=='e3' else [None]):
                for mode in modes:
                    cold_fixture(packed)
                    if fragment=='mapping-cold':
                        with (packed/'base.data').open('rb') as stream:
                            while stream.read(8<<20): pass
                    result=sample(work/f'p{pair}-{mode}-{fragment or "main"}',output,raw,packed,mode,pair,args,fragment)
                    samples.append(result)
                    save(output/'samples.json',samples)
        write_samples_csv(output,samples,args.stage)
    finally:
        run('sudo','-n','rm','-rf','--',work)
        if ksm_path.exists(): run('sudo','-n','tee',ksm_path,input=ksm,text=True,stdout=subprocess.DEVNULL)
        save(output/'cleanup.json',dict(runtime_removed=not work.exists(),ksm_restored=ksm.strip()))


if __name__=='__main__': main()
