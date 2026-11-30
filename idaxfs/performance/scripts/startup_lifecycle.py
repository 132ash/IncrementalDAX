"""A/B/C source ancestry, explicit invalidation and one replay per retained cut."""
import json
from pathlib import Path
import time
from native_e1 import Native,Guest,run,save
from native_stages import durable,observe
from native_memory import save_memory,restore_memory
from native import NativeBindings
from native_catalog import NativeCatalog
from sparse_agent import pin


def lifecycle(parent,sessions,work,output,raw,packed,args):
    pin(parent,0)
    result=dict(generations=[],replays=[])
    if getattr(args,'variant','c1')=='c1':result['reporting_flush']=parent.call('catalog-report-free',validate=True)
    initial=parent.call('catalog-transition',phase='base')
    ordinary=initial['ordinary']['ino'];trained=initial['trained']['ino']
    assert parent.catalog.records.get(ordinary) is None
    assert parent.catalog.records[trained]['extents']
    assert initial['ordinary']['cache']['shared_pages']==0
    assert initial['trained']['cache']['shared_pages']==4
    parent.call('mapping-open',file='small',aliases=1)
    parent.call('mapping-scan',file='small')
    result['initial']=initial
    small=parent.call('catalog-layouts',files=['small'])['files'][0]['ino']
    cuts=[]
    for generation,phase,offset,byte in [(1,'B',0,82),(2,'C',4096,83)]:
        changed=parent.call('catalog-transition',phase='grow' if phase=='B' else 'shrink')
        parent.call('mapping-write',file='small',offset=offset,bytes=4096,byte=byte)
        checkpoint=parent.checkpoint([],generation,fanout=True)
        expected=1<<20 if phase=='B' else 16<<10
        verified=parent.call('catalog-transition',phase='verify',ordinary_bytes=expected)
        if phase=='B':assert parent.catalog.records[ordinary]['extents']
        else:assert parent.catalog.records[ordinary]['extents']==[]
        assert verified['ordinary']['cache']['shared_pages']==(expected//4096 if phase=='B' else 0)
        row=parent.catalog.records[small]
        origins={(e['binding'],e['generation']) for e in row['extents']}
        assert len(origins)==generation+1,(phase,row)
        cut=work/phase;cut.mkdir();cuts.append(cut)
        hot=parent.catalog.hot()
        parent.call('unmount-host');parent.call('freeze')
        source=Path(parent.backend.call('checkpoint')['snapshot_config'])
        durable(cut/'disk.json',json.loads(source.read_text()))
        memory=save_memory(parent.guest,cut/'memory',[packed/'base.data',*parent.work.rglob('*.data')],hot_ranges=hot)
        state=parent.catalog.save_prepared_state(cut/'catalog.json')
        run('cp','--reflink=auto',parent.work/'vm/main.qcow2',cut/'root.qcow2')
        parent.guest.vm.qmp.execute('cont');parent.call('thaw')
        result['generations'].append(dict(name=phase,checkpoint=checkpoint,transition=changed,
            verified=verified,source_count=len(origins),file_record=row,catalog_snapshot=state,
            ram_snapshot_bytes=memory['snapshot_bytes']))
    for n,cut in enumerate(cuts):
        child=type(parent).__new__(type(parent));child.work=work/('restore-'+cut.name);child.work.mkdir()
        child.system='native';child.packed=packed;child.backend=child.guest=child.bindings=child.catalog=None
        child.snapshots=[];sessions.append(child)
        child.backend=Native(child.work/'active',packed,snapshot=cut/'disk.json',image_bytes=raw.stat().st_size,
            direct_io=True,cpu_affinity=list(range(16,24)))
        child.guest=Guest(child.work/'vm',child.backend.device,profile=args.profile,script='native_checkpoint_guest.py',
            shared_device=True,reporting=True,deferred=True,root_snapshot=cut/'root.qcow2',external_sources=True,
            reporting_order=args.reporting_order,file_thp=args.file_thp,aperture_bytes=args.aperture_bytes,
            expedited_rcu=True,vcpu_cpus=[1,3,5,7],control_cpus=list(range(16,24)))
        child.guest.active_descriptors=True
        restored=restore_memory(child.guest,json.loads((cut/'memory/memory.json').read_text()))
        child.bindings=NativeBindings(child.backend,child.guest)
        child.catalog=NativeCatalog.restore_prepared_state(child.bindings,cut/'catalog.json')
        child.catalog_input_path=child.catalog.records.base.path
        child.memory_optimized=True;child.diagnostic=False;child.trace_freeze=False
        child.call('thaw')
        content=child.call('mapping-verify',file='small')
        transition=child.call('catalog-transition',phase='verify',ordinary_bytes=(1<<20 if cut.name=='B' else 16<<10))
        # The saved controller state is loaded from disk, independently of C.
        assert child.catalog.records[small]==result['generations'][n]['file_record']
        memory=observe([parent,child],output,'lifecycle-'+cut.name,'small')
        assert memory['qemu_shared_backing_bytes']>0
        assert memory['source_offset_comparison']
        for row in memory['source_offset_comparison']:assert row['different_pfn_bytes']==0,row
        parent.call('mapping-write',file='small',offset=(8+n)*4096,bytes=4096,byte=90+n)
        child.call('mapping-write',file='small',offset=(12+n)*4096,bytes=4096,byte=94+n)
        isolated=[vm.call('mapping-verify',file='small') for vm in (parent,child)]
        stopped=child.stop()
        child.close();child.catalog.records.close();sessions.remove(child)
        result['replays'].append(dict(name=cut.name,restore=restored,content=content,transition=transition,
            memory=memory,isolation=isolated,stopped=stopped))
    started=time.perf_counter_ns();retired=[]
    while time.perf_counter_ns()-started<200_000_000:
        retired.extend(parent.bindings.reclaim());time.sleep(.02)
    live=parent.bindings.manager.bindings
    assert not any(b['refs']==0 for b in live)
    result['final_resources']=dict(live_bindings=len(live),zero_reference_bindings=0,retired=retired,
        qemu_source_fds=__import__('memory_rollout').source_fds(parent.guest.vm.process.pid))
    save(output/'short-lifecycle.json',result)
    return result
