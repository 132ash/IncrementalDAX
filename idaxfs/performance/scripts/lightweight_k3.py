"""Four-VM incremental sharing, 32 roots and retained-version collection."""
import copy
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import time
from native_stages import observe
from native_e1 import save


def run(parent,sessions,session_type,work,raw,packed,args,output,label):
    result=dict(incremental_sharing=parent.guest.lightweight_features.get('incremental_sharing',True),
        generations=[],retained_replays=[],startup=[])
    assert hasattr(parent.catalog,'block_state')
    def child(snapshot,name,version,keep=True):
        selected=copy.copy(args);selected.vcpu_cpus=[2*len(sessions),2*len(sessions)+1]
        started=time.perf_counter_ns()
        s=session_type(work/name,raw,packed,'native',selected,snapshot=snapshot)
        sessions.append(s)
        s.min_native_bytes=parent.min_native_bytes;s.descriptors='trained';s.prepared=None
        initial=s.initial_catalog([],raw.stat().st_size)
        s.memory_optimized=True;s.guest.active_descriptors=True
        policy=parent.guest.source_policy
        s.guest.vm.qmp.execute('x-idax-source-policy',policy);s.guest.source_policy=policy
        s.call('catalog-policy-cache',enabled=True)
        ready=time.perf_counter_ns()
        verify=s.call('catalog-k3',action='scan',generation=version)
        assert initial['files']==0 and initial['base_record_encodes']==0
        row=dict(name=name,startup_ns=ready-started,first=verify,initial=initial,
            index=s.call('catalog-block-root',action='stats'))
        if not keep:stop(s)
        return s,row
    def stop(s):
        s.call('catalog-k3',action='close')
        s.stop();s.close();s.catalog.records.close();sessions.remove(s)
    result['create']=parent.call('catalog-k3',action='create')
    first=None;latest=[]
    for generation in range(1,33):
        written=parent.call('catalog-k3',action='write',generation=generation)
        started=time.perf_counter_ns()
        cp=parent.checkpoint([],generation,fanout=generation==1)
        complete=time.perf_counter_ns()-started
        assert cp['native']['payload_copy_bytes']==0
        latest.append((generation,cp['snapshot']))
        if first is None:first=latest[-1]
        if len(latest)>2:
            old=latest.pop(0)
            if old!=first:parent.backend.block_gc.release(old[1])
        verified=parent.call('catalog-k3',action='scan',generation=generation)
        gc=parent.backend.block_gc.collect()
        row=dict(generation=generation,write=written,checkpoint=cp,complete_ns=complete,
            verify=verified,index=parent.call('catalog-block-root',action='stats'),gc=gc)
        if generation in (1,8,32):
            row['catalog_state']=parent.call('catalog-state')
            row['registration']=parent.call('catalog-registration')
            row['mapping']=parent.guest.vm.qmp.execute('x-idax-query-mapping')
        result['generations'].append(row)
        if generation in (1,8,32):save(output/(label+'-generation-'+str(generation)+'.json'),row)
        if generation==1:
            handoff=cp['handoff']['fanout']
            result['first_handoff']=dict(bytes=handoff['bytes'],batches=handoff['resident_batches'],
                ranges=sum(p['ranges'] for p in handoff['resident_profile']))
            if result['incremental_sharing']:
                assert result['first_handoff']['ranges']<=4096, result['first_handoff']
            starts=[child(cp['snapshot'],'initial-child-'+str(n),1)[1] for n in range(3)]
            result['sharing_starts']=starts
            # The observation's free-page-reporting wait also gives file-THP
            # promotion time to invalidate host PTEs. Refault all retained
            # mappings after that wait, immediately before physical sampling.
            def touch():
                with ThreadPoolExecutor(max_workers=4) as executor:
                    result['sharing_touch']=list(executor.map(
                        lambda s:s.call('catalog-k3',action='touch',generation=1),sessions))
                if getattr(args,'checkpoint_diagnostic',False):source_positions('after-touch')
            if getattr(args,'checkpoint_diagnostic',False):
                audits=[s.call('trajectory-lightweight',bench='lightweight',action='k3-audit') for s in sessions]
                save(output/(label+'-sharing-audit.json'),audits)
                for n,s in enumerate(sessions):
                    pid=s.guest.vm.process.pid
                    for kind in ('maps','smaps'):
                        (output/(label+'-qemu-'+str(n)+'-'+kind+'.txt')).write_text(Path(f'/proc/{pid}/{kind}').read_text())
            def source_positions(boundary):
                from memory import backing_positions
                values=[]
                for s in sessions:
                    pid=s.guest.vm.process.pid;identities=[]
                    for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
                        fields=line.split()
                        if fields[-1].endswith('.data'):
                            identities.append((os.makedev(*(int(v,16) for v in fields[3].split(':'))),int(fields[4])))
                    positions=backing_positions(pid,identities)
                    values.append(dict(pid=pid,positions=[[*key,pfn] for key,pfn in positions.items()]))
                save(output/(label+'-positions-'+boundary+'.json'),values)
            diagnostic=getattr(args,'checkpoint_diagnostic',False)
            if diagnostic:source_positions('before-settle')
            result['sharing_memory']=observe(sessions,output,label+'-incremental','lightweight-k3/0',
                before_sample=touch)
            comparisons=result['sharing_memory']['source_offset_comparison']
            assert len(comparisons)==6 and all(p['different_pfn_bytes']==0 for p in comparisons)
            if result['incremental_sharing']:
                assert all(p.get('common_body_bytes',p['common_bytes'])>=32<<20 for p in comparisons)
            for s in list(sessions[1:]):stop(s)
    for generation,snapshot in [first,*latest]:
        _,row=child(snapshot,'retained-'+str(generation),generation)
        result['retained_replays'].append(row)
    result['retained_memory']=observe(sessions,output,label+'-retained','lightweight-k3/0')
    assert len(parent.backend.block_gc.retained)==3
    for s in list(sessions[1:]):stop(s)
    for first_file,last_file in ((0,1000),(1000,10000)):
        parent.call('catalog-k3',action='unvisited',first=first_file,last=last_file)
        cp=parent.checkpoint([],32+last_file)
        _,row=child(cp['snapshot'],'unvisited-'+str(last_file),32,keep=False)
        result['startup'].append(dict(unvisited_files=last_file,**row))
        parent.backend.block_gc.release(cp['snapshot'])
    parent.call('catalog-k3',action='close')
    result['final_gc']=parent.backend.block_gc.collect()
    return result
