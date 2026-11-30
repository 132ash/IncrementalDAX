"""Continuous tools and checkpoints with a common, bounded measurement path."""
from functools import wraps
import json
import sys
import time
import shutil
from pathlib import Path
from native_e1 import ROOT, Guest, vm_module


class Trace:
    def __init__(self,diagnostic=False):
        self.diagnostic=diagnostic
        self.events=[]
        self.originals=[]

    def wrap(self, owner, method, kind):
        original=getattr(owner,method)
        @wraps(original)
        def measured(instance, operation, *args, **kwargs):
            start=time.perf_counter_ns();cpu=time.thread_time_ns()
            channel=getattr(instance,'channel',None)
            before=dict(channel.metrics) if channel else {}
            if self.diagnostic and kind=='guest' and operation in ('catalog-changes','catalog-resident','catalog-handoff','catalog-hot'):
                kwargs['checkpoint_diagnostic']=True
            result=original(instance,operation,*args,**kwargs)
            end=time.perf_counter_ns()
            row=dict(kind=kind,operation=operation,start_ns=start,end_ns=end,
                elapsed_ns=end-start,cpu_ns=time.thread_time_ns()-cpu,
                instance=str(getattr(getattr(instance,'vm',None),'work','')))
            if channel:row['transport']={k:v-before[k] for k,v in channel.metrics.items()}
            if kind=='qmp' and hasattr(instance,'last_timing'):row['transport']=dict(instance.last_timing)
            if kind=='qmp':
                row['instance']=instance.socket.getpeername()
                row['request_id']=getattr(instance,'sequence',None)
            if isinstance(result,dict):
                row['metrics']={k:v for k,v in result.items() if isinstance(v,(int,float,bool))}
                if 'guest_segments' in result:row['guest_segments']=result['guest_segments']
                if isinstance(result.get('files'),list):row['files']=len(result['files'])
                if isinstance(result.get('rows'),list):row['rows']=len(result['rows'])
            if len(self.events)>=16384:raise RuntimeError('checkpoint measurement event bound')
            self.events.append(row)
            return result
        self.originals.append((owner,method,original));setattr(owner,method,measured)

    def __enter__(self):
        self.wrap(Guest,'call','guest')
        self.wrap(Guest,'call_binary','guest-binary')
        self.wrap(vm_module.QMP,'execute','qmp')
        return self

    def __exit__(self,*unused):
        for owner,method,original in reversed(self.originals):setattr(owner,method,original)


def implementation(args):
    import native_catalog, native_memory, qmp
    frozen=args.variant in ('c0','c0-repeat','p1','p2','p2fd','p3','p4','p4fd','p4flush','p4pipe','p4wb')
    base=ROOT/('build/checkpoint-latency-'+('c0' if args.variant=='c0-repeat' else args.variant)) if frozen else ROOT
    return dict(controller=native_catalog.__file__,memory=native_memory.__file__,qmp=qmp.__file__,
        guest=str(base/'performance/scripts/native_checkpoint_guest.py'),
        guest_catalog=str(base/'performance/scripts/demand_catalog_guest.py'),
        kernel=str(getattr(args,'kernel_path',ROOT/f'build/kernel-{args.profile}/arch/x86/boot/bzImage')),
        qemu=str(getattr(args,'qemu_path',ROOT/'build/qemu/qemu-system-x86_64')),
        backend=str(getattr(args,'native_binary',ROOT/'target/release/idax-overlaybd')),
        harness=str(Path(__file__).resolve()),command=list(sys.argv))


def trajectory(parent,sessions,work,output,raw,packed,system,pair,args):
    from demand_branch import branch
    from checkpoint_prepare_control import configure,before_tool,after_tool
    application=args.stage=='trajectory-a'
    if application:
        fixture=json.loads((ROOT/'build/sparse-agent-fixtures/xarray-6992/fixture.json').read_text())
        parent.call('agent-setup',env=fixture['env'],baseline={'offline':[]},discover=False)
        parent.call('catalog-branch-marker')
        parent.call('mapping-open',file='branch-marker',aliases=1)
        command='cd /testbed && /opt/miniconda3/envs/testbed/bin/python -c "import numpy, xarray; print(xarray.__version__)"'
        actions=[('import-cold',command),('import-hot',command),
            ('search',"cd /testbed && grep -R -n 'def groupby' xarray/core"),
            ('groupby-tests',"cd /testbed && /opt/miniconda3/envs/testbed/bin/python -m pytest xarray/tests/test_groupby.py -k 'dropna or nan' -q")]
        if getattr(args,'tool_diagnostic',False):actions[-1]=(actions[-1][0],actions[-1][1]+' --durations=5')
    else:
        parent.call('trajectory-step',step=0)
        actions=[(name,None) for name in ('read-only','small-writes','rename-links','pwrite','mmap-store','threshold','sparse-trained','mixed-source')]
    if getattr(args,'readonly_tools',False):actions=[('read-only',actions[0][1])]*len(actions)
    preparation=configure(parent,args)
    anchor_start=time.perf_counter_ns();wall=time.time_ns();anchor_end=time.perf_counter_ns()
    anchor=dict(monotonic_ns=(anchor_start+anchor_end)//2,realtime_ns=wall,error_ns=anchor_end-anchor_start)
    rows=[];begin=time.perf_counter_ns()
    with Trace(getattr(args,'checkpoint_diagnostic',False)) as trace:
        for n,(name,command) in enumerate(actions,1):
            before_tool(preparation)
            start=time.perf_counter_ns()
            value=(parent.call('agent-action',command=command,timeout_seconds=120) if application else
                parent.call('trajectory-step',step=1 if getattr(args,'readonly_tools',False) else n,large=args.stage=='trajectory-large'))
            tool_end=time.perf_counter_ns()
            if application:assert value['exit_code']==0 and not value['timeout'],value
            row=dict(variant=args.variant,repeat_id=pair,trajectory_id=f'{args.stage}-{pair}-{args.variant}',
                tool_round=n,checkpoint_id=f'CP{n}',generation=n,instance='parent',name=name,
                start_ns=start,end_ns=tool_end,host_ns=tool_end-start,tool=value)
            rows.append(row)
            row['preparation']=after_tool(preparation,parent.guest,args)
            if n<len(actions):
                cp_start=time.perf_counter_ns()
                row['checkpoint']=parent.checkpoint([],n)
                row['checkpoint_ns']=time.perf_counter_ns()-cp_start
                row['inter_tool_ns']=time.perf_counter_ns()-tool_end
        args.trajectory_prepared=True;args.generation=len(actions)
        if getattr(args,'no_final_fanout',False):
            if preparation:preparation.close()
            end=time.perf_counter_ns()
            getattr(args,'phase_hook',lambda name:None)('tools-complete')
            from native_stages import observe
            memory=observe([parent],output,f'{args.stage}-{pair}-{args.variant}-no-fanout','branch-marker' if application else 'shared')
            if application:parent.call('agent-teardown')
            fanout=None
        else:
            fanout=branch(parent,sessions,work,output,raw,packed,system,args)
            memory=None;end=fanout['suffix_completed_ns']
    if getattr(args,'checkpoint_diagnostic',False):
        for session in sessions:
            shutil.copy2(session.guest.vm.work/'main-kvm.log',output/f'{args.stage}-{pair}-{args.variant}-{session.work.name}-qmp.log')
    return dict(clock_anchor=anchor,schema_version=2,implementation=implementation(args),tools=rows,fanout=fanout,
        preparation=preparation.report() if preparation else None,no_fanout_memory=memory,end_ns=end,
        tool_total_ns=sum(r['host_ns'] for r in rows),
        ordinary_total_ns=sum(r.get('checkpoint_ns',0) for r in rows),
        final_tool_to_ready_ns=fanout['ready_at_ns']-rows[-1]['end_ns'] if fanout else 0,
        measured_wall_ns=time.perf_counter_ns()-begin,events=trace.events)
