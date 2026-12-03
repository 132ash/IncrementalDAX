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
    block=hasattr(parent.catalog,'audit_file')
    def record(session,ino,name):
        return session.catalog.audit_file(name) if block else session.catalog.records.get(ino)
    if parent.guest.lightweight_features.get('omit_unused_sata'):
        pci=parent.guest.vm.qmp.execute('query-pci')
        classes=[d['class_info']['class'] for bus in pci for d in bus['devices']]
        assert 0x0106 not in classes,classes
        result['pci_classes']=classes
    tails=parent.guest.lightweight_features.get('tail_read',False)
    executable=parent.guest.lightweight_features.get('exec_bounded_hints',False)
    if executable:
        assert parent.call('catalog-lightweight-stats')['exec_bounded_hints']
        before=parent.guest.vm.qmp.execute('x-idax-query-mapping')
        result['exec_window']=parent.call('catalog-exec-window')
        after=parent.guest.vm.qmp.execute('x-idax-query-mapping')
        result['exec_window']['mapping_delta']={k:after[k]-before[k]
            for k in ('hint-requests','hint-bytes','readahead-bytes')}
        assert result['exec_window']['mapping_delta']=={
            'hint-requests':3,'hint-bytes':3*65536,'readahead-bytes':3*65536},result['exec_window']
    if tails:
        if parent.guest.lightweight_features.get('short_read') and not parent.catalog.min_native_bytes:
            result['short_eof']=parent.call('catalog-short-eof')
        read_only=parent.guest.lightweight_features.get('tail_read_only',False)
        exec_fallback=parent.guest.lightweight_features.get('tail_exec_fallback',False)
        if read_only:
            assert parent.call('catalog-lightweight-stats')['tail']['read_only']
        if parent.guest.lightweight_features.get('tail_small_files',False) or executable or read_only or exec_fallback:
            small=parent.guest.lightweight_features.get('tail_small_files',False)
            assert bool(parent.call('catalog-lightweight-stats')['tail']['small_files_only'])==small
            result['tail_scope']=parent.call('catalog-tail-scope',small_files_only=small,read_only=read_only)
        if exec_fallback:
            assert parent.call('catalog-lightweight-stats')['tail']['exec_fallback']
            result['tail_exec']=parent.call('catalog-tail-exec')
        before_tail=parent.call('catalog-lightweight-stats')['tail']['filled']
        result['tail_base']=parent.call('catalog-tail-check',version=0)
        result['tail_base_stats']=parent.call('catalog-lightweight-stats')['tail']
        expected_tail=1 if parent.guest.lightweight_features.get('tail_full_page_files',False) else 2
        if read_only:
            assert result['tail_base_stats']['filled']==before_tail,result['tail_base_stats']
        else:
            assert result['tail_base_stats']['filled']>=before_tail+expected_tail,result['tail_base_stats']
    if getattr(args,'variant','c1')=='c1':result['reporting_flush']=parent.call('catalog-report-free',validate=True)
    initial=parent.call('catalog-transition',phase='base')
    ordinary=initial['ordinary']['ino'];trained=initial['trained']['ino']
    ordinary_shared=(16<<10)>=parent.catalog.min_native_bytes
    assert bool(record(parent,ordinary,'ordinary')['extents'])==ordinary_shared
    assert record(parent,trained,'trained-small')['extents']
    short=parent.guest.lightweight_features.get('short_read',False)
    assert initial['ordinary']['cache']['shared_pages']==(4 if ordinary_shared and not short else 0)
    assert initial['trained']['cache']['shared_pages']==(0 if short else 4)
    parent.call('mapping-open',file='trained-small',aliases=2)
    parent.call('mapping-scan',file='trained-small')
    result['small_alias']=parent.call('mapping-verify',file='trained-small')
    parent.call('mapping-open',file='small',aliases=1)
    parent.call('mapping-scan',file='small')
    result['initial']=initial
    small=parent.call('catalog-layouts',files=['small'])['files'][0]['ino']
    absent=bool(parent.guest.lightweight_features.get('range_query') and tails)
    if absent:
        result['absent_source_grow']=parent.call('catalog-absent-source',action='grow')
        absent_record=record(parent,result['absent_source_grow']['ino'],'absent-source')
        assert not absent_record or not absent_record['extents']
    cuts=[]
    for generation,phase,offset,byte in [(1,'B',0,82),(2,'C',4096,83)]:
        changed=parent.call('catalog-transition',phase='grow' if phase=='B' else 'shrink')
        parent.call('mapping-write',file='small',offset=offset,bytes=4096,byte=byte)
        if tails:parent.call('catalog-tail-check',action='write',version=generation)
        checkpoint=parent.checkpoint([],generation,fanout=True)
        if absent:
            result.setdefault('absent_source_generations',[]).append(parent.call('catalog-absent-source'))
            assert record(parent,result['absent_source_grow']['ino'],'absent-source')['extents']
        if tails:result.setdefault('tail_generations',[]).append(parent.call('catalog-tail-check',version=generation))
        expected=1<<20 if phase=='B' else 16<<10
        verified=parent.call('catalog-transition',phase='verify',ordinary_bytes=expected)
        eligible=expected>=parent.catalog.min_native_bytes
        assert bool(record(parent,ordinary,'ordinary')['extents'])==eligible
        assert verified['ordinary']['cache']['shared_pages']==(
            expected//4096 if eligible and not (short and expected<512<<10) else 0)
        row=record(parent,small,'small')
        origins={(e['binding'],e['generation']) for e in row['extents']}
        assert len(origins)==generation+1,(phase,row)
        cut=work/phase;cut.mkdir();cuts.append(cut)
        if parent.guest.lightweight_features.get('restore_hints') and not parent.catalog.min_native_bytes:
            result.setdefault('short_hint_parent',[]).append(parent.call('catalog-short-hint'))
        parent.call('unmount-host');parent.call('freeze')
        hot=parent.catalog.hot()
        source=Path(parent.backend.call('checkpoint')['snapshot_config'])
        if block:parent.catalog.checkpoint_update()
        durable(cut/'disk.json',json.loads(source.read_text()))
        memory=save_memory(parent.guest,cut/'memory',[packed/'base.data',*parent.work.rglob('*.data'),
            *parent.work.rglob('*.nodes'),*packed.parent.glob('*.nodes')],hot_ranges=hot)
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
            binary=getattr(args,'native_binary',None),direct_io=True,cpu_affinity=list(range(16,24)))
        child.guest=Guest(child.work/'vm',child.backend.device,profile=args.profile,script='native_checkpoint_guest.py',
            shared_device=True,reporting=True,deferred=True,root_snapshot=cut/'root.qcow2',external_sources=True,
            reporting_order=args.reporting_order,file_thp=args.file_thp,aperture_bytes=args.aperture_bytes,
            qemu_path=getattr(args,'qemu_path',None),kernel_path=getattr(args,'kernel_path',None),
            prefault_fd=getattr(args,'prefault_fd',None),
            expedited_rcu=True,vcpu_cpus=[1,3,5,7],control_cpus=list(range(16,24)))
        child.guest.active_descriptors=True
        restored=restore_memory(child.guest,json.loads((cut/'memory/memory.json').read_text()))
        child.bindings=NativeBindings(child.backend,child.guest)
        child.catalog=NativeCatalog.restore_prepared_state(child.bindings,cut/'catalog.json')
        child.catalog_input_path=Path(child.catalog.block_state['path']) if block else child.catalog.records.base.path
        child.memory_optimized=True;child.diagnostic=False;child.trace_freeze=False
        child.call('thaw')
        if parent.guest.lightweight_features.get('restore_hints'):
            state=child.guest.vm.qmp.execute('x-idax-query-mapping')
            assert state['hints-restored'] and 0<state['hint-restore-ranges']<=4096,state
            assert restored['policy_reset']['restored_hints']
            if parent.guest.lightweight_features.get('hint_prefault'):
                limit=parent.guest.lightweight_features.get('hint_prefault_limit',2<<20)
                assert 0<=state['hint-prefault-bytes']<=limit,state
                assert state['hint-prefault-ranges']<=limit//4096,state
                if not parent.catalog.min_native_bytes:assert state['hint-prefault-bytes']>0,state
                result.setdefault('hint_prefault',[]).append({k:v for k,v in state.items() if k.startswith('hint-prefault-')})
            if not parent.catalog.min_native_bytes:
                before=child.call('catalog-lightweight-stats')['short_prepare_calls']
                content=child.call('catalog-short-hint')
                after=child.call('catalog-lightweight-stats')['short_prepare_calls']
                assert after==before,(before,after)
                result.setdefault('short_hint_replays',[]).append(dict(content=content,
                    prepare_calls=after-before,restored_ranges=state['hint-restore-ranges'],
                    restore_ns=state['hint-restore-ns']))
        if absent:result.setdefault('absent_source_replays',[]).append(child.call('catalog-absent-source'))
        if tails:
            result.setdefault('tail_replays',[]).append(dict(name=cut.name,
                restored=child.call('catalog-tail-check',version=n+1),
                lifecycle=child.call('catalog-tail-check',action='exercise',version=n+1)))
        content=child.call('mapping-verify',file='small')
        small_alias=child.call('mapping-verify',file='trained-small')
        transition=child.call('catalog-transition',phase='verify',ordinary_bytes=(1<<20 if cut.name=='B' else 16<<10))
        # The saved controller state is loaded from disk, independently of C.
        assert record(child,small,'small')==result['generations'][n]['file_record']
        memory=observe([parent,child],output,'lifecycle-'+cut.name,'small')
        assert memory['qemu_shared_backing_bytes']>0
        assert memory['source_offset_comparison']
        for row in memory['source_offset_comparison']:assert row['different_pfn_bytes']==0,row
        parent.call('mapping-write',file='small',offset=(8+n)*4096,bytes=4096,byte=90+n)
        child.call('mapping-write',file='small',offset=(12+n)*4096,bytes=4096,byte=94+n)
        isolated=[vm.call('mapping-verify',file='small') for vm in (parent,child)]
        stopped=child.stop()
        child.close();child.catalog.records.close();sessions.remove(child)
        result['replays'].append(dict(name=cut.name,restore=restored,content=content,small_alias=small_alias,transition=transition,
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
