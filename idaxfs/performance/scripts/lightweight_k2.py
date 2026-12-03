"""K2: one or seven independent VMs sharing exact small-file source bytes."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
import time
from native_stages import cold_fixture,observe


def run(sessions,session_type,work,raw,packed,system,args,prepared,output,label,monitor):
    count=int(args.stage[-1]);starts=[]
    def pin(session,n):
        cpus=session.guest.vm.qmp.execute('query-cpus-fast')
        for row in cpus:
            os.sched_setaffinity(row['thread-id'],{(n*2+row['cpu-index']%2)%14})
    pin(sessions[0],0)
    for n in range(1,count):
        child_args=copy.copy(args);child_args.vcpu_cpus=[n*2,n*2+1]
        started=time.perf_counter_ns()
        session=session_type(work/('independent-'+str(n)),raw,packed,system,child_args)
        sessions.append(session)
        for name in ('descriptors','compact','min_native_bytes','prepared','catalog_format','catalog_input_path'):
            setattr(session,name,getattr(sessions[0],name))
        value=session.initial_catalog([],raw.stat().st_size)
        session.memory_optimized=True;session.guest.active_descriptors=True
        policy=sessions[0].guest.source_policy
        session.guest.vm.qmp.execute('x-idax-source-policy',policy);session.guest.source_policy=policy
        session.call('catalog-policy-cache',enabled=args.hint_cache=='on')
        session.call('mapping-ready');pin(session,n)
        starts.append(dict(elapsed_ns=time.perf_counter_ns()-started,initial=value))
    for session in sessions:session.retire_timeout=60
    def each(action,probe_name=None,**kwargs):
        def one(s):return s.call('trajectory-lightweight',bench='lightweight',action=action,**kwargs)
        def io():
            result={}
            for line in (monitor.path/'io.stat').read_text().splitlines():
                device,*fields=line.split()
                result[device]={k:int(v) for k,v in (field.split('=') for field in fields)}
            return result
        probe=None
        if probe_name and getattr(args,'tool_diagnostic',False):
            from lightweight_host_probe import HostProbe
            probe=HostProbe(sessions,output,label+'-'+probe_name)
        before_io=io()
        before_cpu=cpu()
        start=time.perf_counter_ns()
        try:
            with ThreadPoolExecutor(max_workers=count) as executor:rows=list(executor.map(one,sessions))
            wall=time.perf_counter_ns()-start
            work_cpu=cpu()-before_cpu
        finally:
            diagnostic=probe.close() if probe else None
        after_io=io()
        delta={device:{k:v-before_io.get(device,{}).get(k,0) for k,v in values.items()}
               for device,values in after_io.items()}
        result=dict(wall_ns=wall,rows=rows,host_start_ns=start,host_end_ns=start+wall,
                    io_delta=delta,host_cpu_us=work_cpu,
                    slowest_ns=max(r['elapsed_ns'] for r in rows))
        if diagnostic:result['host_diagnostic']=diagnostic
        return result
    def cpu():return int(next(l.split()[1] for l in (monitor.path/'cpu.stat').read_text().splitlines() if l.startswith('usage_usec ')))
    cases=[]
    for kind in ('read','mmap'):
        each('k2-reset')
        for s in sessions:
            s.guest.vm.qmp.execute('x-idax-drop-mappings')
            if s.guest.lightweight_features.get('retained_hints'):
                s.guest.vm.qmp.execute('x-idax-reset-hints')
                assert s.guest.vm.qmp.execute('x-idax-query-mapping')['hint-ranges']==0
        reset=cold_fixture(packed)
        start_cpu=cpu();start=time.perf_counter_ns()
        row=dict(kind=kind,reset=reset,cold=each('k2-scan',kind=kind,probe_name=kind+'-cold'))
        row['hot']=each('k2-scan',kind=kind,repeats=5)
        each('k2-close');row['remap']=each('k2-scan',kind=kind)
        row['work_ns']=time.perf_counter_ns()-start;row['cpu_us']=cpu()-start_cpu
        row['registration']=[s.call('catalog-registration') for s in sessions]
        row['catalog']=[s.call('catalog-state') for s in sessions]
        row['mapping']=[s.guest.vm.qmp.execute('x-idax-query-mapping') for s in sessions]
        for s,m in zip(sessions,row['mapping']):
            if s.guest.lightweight_features.get('retained_hints'):
                assert m['retained-hints'] and 0<m['hint-ranges']<=4096 and not m['hint-errors'],m
        row['lightweight']=[s.call('catalog-lightweight-stats') if
            any(s.guest.lightweight_features.get(k,False) for k in ('compact_windows','short_read')) else None
            for s in sessions]
        row['resident_reads']=[s.backend.call('resident-metrics')
            if s.guest.lightweight_features.get('resident_reads',False) else None for s in sessions]
        row['memory']=observe(sessions,output,label+'-'+kind,'lightweight-k2/0')
        # The host cgroup owns the body pages. Reclaim under a lower quota,
        # then count all refault and re-read work before restoring the quota.
        each('k2-close')
        high=monitor.path/'memory.high';old=high.read_text()
        current=int((monitor.path/'memory.current').read_text())
        pressure=max(64<<20,current-(24<<20));high.write_text(str(pressure))
        before=(monitor.path/'memory.stat').read_text();start_cpu=cpu();start=time.perf_counter_ns()
        try:
            try:(monitor.path/'memory.reclaim').write_text(str(24<<20))
            except OSError as e:
                if e.errno!=11:raise
            row['reread']=each('k2-scan',kind=kind,probe_name=kind+'-reread')
            row['pressure']=dict(high=pressure,elapsed_ns=time.perf_counter_ns()-start,
                cpu_us=cpu()-start_cpu,before=before,after=(monitor.path/'memory.stat').read_text())
        finally:high.write_text(old)
        # Observe both implementations after the measured reclaim/read interval,
        # as for cold/hot/remap above. Keep the observation cost in the full
        # monitored interval and report it separately from workload CPU.
        start_cpu=cpu();start=time.perf_counter_ns()
        row['reread_mapping']=[s.guest.vm.qmp.execute('x-idax-query-mapping') for s in sessions]
        row['reread_observation']=dict(elapsed_ns=time.perf_counter_ns()-start,
                                      cpu_us=cpu()-start_cpu)
        if any(s.guest.lightweight_features.get('retained_hints') for s in sessions):
            assert all(m['hint-range-peak']<=4096 and not m['hint-errors'] and
                       not m['hint-readahead-errors'] for m in row['reread_mapping'])
            calls=sum(m['hint-readahead-calls']-b['hint-readahead-calls']
                      for m,b in zip(row['reread_mapping'],row['mapping']))
            prepared_bytes=sum(m['hint-readahead-bytes']-b['hint-readahead-bytes']
                               for m,b in zip(row['reread_mapping'],row['mapping']))
            assert calls*4096<=prepared_bytes<=calls*65536,(calls,prepared_bytes)
            body_read=sum(io.get('rbytes',0) for io in row['reread']['io_delta'].values())
            if count==1 and body_read>(1<<20):assert calls>0,(calls,body_read)
        each('k2-close');cases.append(row)
    lifecycle=each('k2-lifecycle')
    final_mapping=[s.guest.vm.qmp.execute('x-idax-query-mapping') for s in sessions]
    for s,m in zip(sessions,final_mapping):
        if s.guest.lightweight_features.get('retained_hints'):
            assert m['hint-range-peak']<=4096 and not m['hint-errors'],m
    device=(packed/'base.data').stat().st_dev
    return dict(vms=count,input=json.loads((packed/'lightweight-input.json').read_text()),
                source_io_device=f'{os.major(device)}:{os.minor(device)}',
                starts=starts,cases=cases,lifecycle=lifecycle,
                final_mapping=final_mapping)
