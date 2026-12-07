"""Compaction/retirement correctness and multi-generation experiment helpers."""
from phase1 import ROOT
from common import p4, save, select_task, finish_record
from mechanisms import Session, disk_usage
from lifecycle import complete_chain, probe
from control import command
from pathlib import Path
import csv
import json
import os
import statistics
import time

MIB=1<<20


def configure(output, *, gc=True, compact='auto', selective=True, budget=24, interval=100):
    os.environ.update(IDAX_NATIVE_GC='on' if gc else 'off', IDAX_COMPACT_MODE=compact,
        IDAX_COMPACT_SELECTIVE='on' if selective else 'off', IDAX_COMPACT_MAX_SOURCES=str(budget),
        IDAX_COMPACT_MAX_NODES=str(budget), IDAX_COMPACT_MIN_RECLAIM_BYTES=str(32*MIB),
        IDAX_COMPACT_MIN_LIVENESS='.30', IDAX_NATIVE_GC_BUDGET='64',IDAX_NATIVE_GC_INTERVAL_MS=str(interval),
        IDAX_NATIVE_GC_TRACE=str(output/'native-gc.jsonl'), IDAX_RETIRED_BINDINGS='on',
        IDAX_BINDING_DRAIN='on', IDAX_GUEST_REPLY_BATCH='on', IDAX_HANDOFF_BATCH='on',
        IDAX_BUNDLE_BATCH_SYNC='on',IDAX_BROKER_READY_POLL='on',IDAX_NATIVE_QUEUES='1',IDAX_PRE_FREEZE_SYNC='off')


def write_files(instance, files):
    # Ordinary filesystem writes, with no filesystem-specific metadata injection.
    script='import os\n'
    for name,size,value in files:
        script+=f'with open({name!r},"r+b" if os.path.exists({name!r}) else "wb") as stream:\n stream.write(bytes([{value}])*{size}); stream.truncate({size}); stream.flush(); os.fsync(stream.fileno())\n'
    p4.cli('exec',instance['sid'],'--','python3','-c',script)
    for name,size,value in files:
        assert probe(instance['work'],name)['sum']==size*value


def check_file(instance,name,size,value):
    script=f'with open({name!r},"rb") as stream:\n data=stream.read()\nassert data == bytes([{value}])*{size}, (len(data), data[:16])\nprint("byte-equal")'
    assert p4.cli('exec',instance['sid'],'--','python3','-c',script)=='byte-equal'


def root_of(instance):
    image=json.loads((instance['work']/'native/image.json').read_text())
    return json.loads(Path(image['nativeIndex']).read_text())


def identities(root):
    return {(Path(s['path']).stat().st_dev,Path(s['path']).stat().st_ino):s
        for kind in ('sources','nodes') for s in root[kind] if s}


def native_usage(base_inodes):
    files={}
    for path in p4.WORK.rglob('*'):
        try:
            if not path.is_file() or path.is_symlink() or path.parent.name not in ('native','idax','idax-restored'):continue
            st=path.stat();key=st.st_dev,st.st_ino
            if key in base_inodes:continue
            files.setdefault(key,dict(bytes=st.st_size,allocated=st.st_blocks*512,links=[]))['links'].append(str(path))
        except FileNotFoundError:pass
    return dict(allocated_bytes=sum(r['allocated'] for r in files.values()),
        logical_bytes=sum(r['bytes'] for r in files.values()),unique_inodes=len(files),
        hardlinks=sum(len(r['links']) for r in files.values()))


def sharing(children,name,size,value,output,label,base_inodes=()):
    views=[]
    for n,child in enumerate(children):
        view=complete_chain(child['work'],name,bytes([value])*size,base_inodes)
        save(output/f'{label}-{n}.json',view)
        with (output/f'{label}-{n}.csv').open('w') as stream:
            writer=csv.DictWriter(stream,fieldnames=['offset','gpa','hva','host_pfn','source_device','source_inode','source_offset'],extrasaction='ignore')
            writer.writeheader();writer.writerows(view['pages'])
        views.append(view)
    count=len(views[0]['pages'])
    shared=sum(len({v['pages'][i]['host_pfn'] for v in views})==1 for i in range(count))
    assert shared==count,(label,shared,count)
    return dict(pages=count,shared_pages=shared,source_inodes=sorted({(p['source_device'],p['source_inode']) for v in views for p in v['pages']}),
        pfn_union_bytes=len({p['host_pfn'] for v in views for p in v['pages']})*4096,evidence=f'{label}-*.csv')


def gc_rows(output):
    path=output/'native-gc.jsonl'
    rows=[json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    assert all(r['examined']<=64 and r['scanned_entries']<=64 for r in rows)
    assert all(not r['errors'] for r in rows),[r for r in rows if r['errors']][-2:]
    return rows


def wait_removed(paths,output,seconds=10):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        gc_rows(output)
        if all(not Path(p).exists() for p in paths):return
        time.sleep(.1)
    raise AssertionError('unreclaimed native paths: '+str([p for p in paths if Path(p).exists()]))


def inode_paths(keys):
    paths=[]
    for path in p4.WORK.rglob('*'):
        try:
            # A freed inode number may immediately be reused by vm_state.bin
            # or a log. Only immutable native sources can be old hardlinks.
            if path.parent.name not in ('native','idax','idax-restored'):continue
            if not (path.name.startswith('source-') or path.suffix in ('.data','.nodes')):continue
            if path.is_symlink() or not path.is_file():continue
            st=path.stat()
            if (st.st_dev,st.st_ino) in keys:paths.append(str(path))
        except FileNotFoundError:pass
    return paths


def wait_inodes_removed(keys,output,seconds=10):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        gc_rows(output)
        paths=inode_paths(keys)
        if not paths:return
        time.sleep(.1)
    raise AssertionError('remaining old-source hardlinks: '+str(paths))


def capture_metadata(capture):
    return json.loads((Path(capture['path']).parent/'idax/idax.json').read_text())


def private_probe(instance,name,size,value,output,locked=False):
    script=output/'private-probe.py'
    script.write_text('''import ctypes,fcntl,mmap,os,time
from pathlib import Path
file=open(NAME,'rb')
mapping=mmap.mmap(file.fileno(),SIZE,flags=mmap.MAP_PRIVATE,prot=mmap.PROT_READ|mmap.PROT_WRITE)
mapping[0]=171
if LOCKED:
 libc=ctypes.CDLL(None,use_errno=True)
 libc.mmap.restype=ctypes.c_void_p
 libc.mmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_long]
 address=libc.mmap(None,SIZE,mmap.PROT_READ,mmap.MAP_PRIVATE,file.fileno(),0)
 assert address!=ctypes.c_void_p(-1).value,ctypes.get_errno()
 assert ctypes.string_at(address,SIZE)==bytes([VALUE])*SIZE
 assert libc.mlock(ctypes.c_void_p(address),ctypes.c_size_t(SIZE))==0,ctypes.get_errno()
 # VM_MIXEDMAP belongs to VM_SPECIAL: Linux mlock_fixup is a no-op.
 smaps=Path('/proc/self/smaps').read_text()
 Path('/run/idax-private-smaps').write_text(smaps)
 assert int(Path('/proc/self/status').read_text().split('VmLck:')[1].split()[0])==0
 # Hold actual GUP references in an unread pipe across compaction.
 class IOVec(ctypes.Structure):
  _fields_=[('base',ctypes.c_void_p),('length',ctypes.c_size_t)]
 read_fd,write_fd=os.pipe()
 fcntl.fcntl(write_fd,fcntl.F_SETPIPE_SZ,65536)
 vec=IOVec(address,SIZE)
 libc.vmsplice.restype=ctypes.c_ssize_t
 assert libc.vmsplice(write_fd,ctypes.byref(vec),1,0)==SIZE,ctypes.get_errno()
Path('/run/idax-private-ready').write_text('ready')
while not Path('/run/idax-private-stop').exists():
 if Path('/run/idax-private-check').exists():
  assert mapping[:]==bytes([171])+bytes([VALUE])*(SIZE-1)
  if LOCKED:assert ctypes.string_at(address,SIZE)==bytes([VALUE])*SIZE
  Path('/run/idax-private-result').write_text('byte-equal')
  Path('/run/idax-private-check').unlink()
 time.sleep(.02)
if LOCKED:
 assert os.read(read_fd,SIZE)==bytes([VALUE])*SIZE
 os.close(write_fd);os.close(read_fd)
 assert libc.munmap(ctypes.c_void_p(address),ctypes.c_size_t(SIZE))==0
mapping.close();file.close()
Path('/run/idax-private-stopped').write_text('stopped')
'''.replace('NAME',repr(name)).replace('SIZE',str(size)).replace('VALUE',str(value)).replace('LOCKED',str(locked)))
    p4.cli('upload',instance['sid'],str(script),'/run/idax-private.py')
    p4.cli('exec',instance['sid'],'--','sh','-c','python3 /run/idax-private.py >/run/idax-private.log 2>&1 </dev/null &')
    private_command(instance,'ready')


def private_command(instance,operation):
    script='import time\nfrom pathlib import Path\n'
    if operation=='check':
        script+="Path('/run/idax-private-result').unlink(missing_ok=True)\nPath('/run/idax-private-check').write_text('check')\n"
        result='result';expected='byte-equal'
    elif operation=='stop':
        script+="Path('/run/idax-private-stop').write_text('stop')\n"
        result='stopped';expected='stopped'
    else:result='ready';expected='ready'
    script+=f"path=Path('/run/idax-private-{result}')\ndeadline=time.monotonic()+10\nwhile time.monotonic()<deadline:\n if path.exists() and path.read_text()=={expected!r}:break\n time.sleep(.02)\nassert path.exists() and path.read_text()=={expected!r},Path('/run/idax-private.log').read_text()\nprint('ok')\n"
    assert p4.cli('exec',instance['sid'],'--','python3','-c',script)=='ok'


def residual_case(output,old_sibling):
    configure(output)
    session=Session(output,1)
    record=session.record
    record.update(case='P3-C2' if old_sibling else 'P3-C1')
    try:
        parent=session.start()
        big='/testbed/idax-big.bin';small='/testbed/idax-small.bin'
        write_files(parent,[(big,32*MIB,71),(small,16<<10,89)])
        old_children,first=session.fork(parent,1,'first-generation')
        old=old_children[0]
        # Both files must come from the same immutable generation.
        big_view=sharing([old],big,32*MIB,71,output,'old-big',session.base_inodes)
        small_view=sharing([old],small,16<<10,89,output,'old-small',session.base_inodes)
        assert big_view['source_inodes']==small_view['source_inodes']
        old_keys={tuple(k) for k in small_view['source_inodes']}
        before=root_of(parent);old_paths=[v['path'] for k,v in identities(before).items() if k in old_keys]
        assert old_paths and all(Path(p).stat().st_size>=32*MIB for p in old_paths)
        if not old_sibling:session.delete(old)
        private_probe(parent,small,16<<10,89,output)
        write_files(parent,[(big,32*MIB,113)])
        children,capture=session.fork(parent,2,'overwrite-and-compact')
        metadata=capture_metadata(capture)
        compact=metadata['sealed'].get('compaction')
        assert compact and compact['plan']['reason']=='low-liveness',metadata['sealed']
        assert old_keys.isdisjoint(identities(root_of(parent)))
        states=command(parent['work']/'idax.sock',dict(op='query',bindings_only=True))['bindings']
        assert old_keys.isdisjoint({(b['device'],b['inode']) for b in states if b})
        check_file(parent,small,16<<10,89)
        shared_small=sharing(children,small,16<<10,89,output,'new-compact-small',session.base_inodes)
        assert old_keys.isdisjoint({tuple(k) for k in shared_small['source_inodes']})
        shared_big=sharing(children,big,32*MIB,113,output,'new-big',session.base_inodes)
        for instance in [parent,*children]:private_command(instance,'check')
        record.update(compaction=compact,drain=capture['idax'],old_paths=old_paths,
            old_source_inodes=sorted(old_keys),compact_small=shared_small,new_big=shared_big,private_cow_bytes_preserved=True)
        if old_sibling:
            check_file(old,big,32*MIB,71);check_file(old,small,16<<10,89)
            assert all(Path(p).is_file() for p in old_paths),'old sibling lease was not honored'
            record['old_sibling_unchanged']=True
            record['disk_with_old_sibling']=native_usage(session.base_inodes)
            session.delete(old)
        wait_removed(old_paths,output)
        wait_inodes_removed(old_keys,output)
        rows=gc_rows(output)
        assert all(any(p in r['removed'] for r in rows) for p in old_paths)
        record['old_sources_unlinked']=True
        record['disk_after_retirement']=native_usage(session.base_inodes)
        record['gc_reclaimed_bytes']=sum(r['reclaimed_disk_blocks_bytes'] for r in rows)
        if old_sibling:
            # GC can unlink the parent's retired alias just before the old
            # runtime's TempDir removes its last hardlink. Attribute neither
            # that last-link event nor its blocks to the GC unlink counter.
            reclaimed=record['disk_with_old_sibling']['allocated_bytes']-record['disk_after_retirement']['allocated_bytes']
            assert reclaimed>=32*MIB,reclaimed
            record['lifecycle_disk_reclaimed_bytes']=reclaimed
            record['gc_counter_scope']='blocks on last-link GC unlinks; runtime directory destruction accounted by disk delta'
        else:assert record['gc_reclaimed_bytes']>=32*MIB
        record['passed']=True
    except Exception as error:
        record['error']=repr(error)
        # Capture runtime/binding evidence before cleanup removes live directories.
        for index,instance in enumerate(session.owned):
            try:save(output/f'failure-root-{index}.json',root_of(instance))
            except Exception:pass
            try:save(output/f'failure-bindings-{index}.json',command(instance['work']/'idax.sock',dict(op='query',bindings_only=True)))
            except Exception:pass
        raise
    finally:
        session.close()
    return record


def pinned_case(output):
    configure(output)
    session=Session(output,1);record=session.record;record['case']='P3-C3-GUP'
    try:
        parent=session.start();big='/testbed/idax-big.bin';small='/testbed/idax-small.bin'
        write_files(parent,[(big,32*MIB,71),(small,16<<10,89)])
        children,_=session.fork(parent,1,'pin-base')
        original=sharing(children,small,16<<10,89,output,'old-pinned-small',session.base_inodes)
        old_keys={tuple(k) for k in original['source_inodes']}
        old_paths=[s['path'] for key,s in identities(root_of(parent)).items() if key in old_keys]
        session.delete(children[0])
        private_probe(parent,small,16<<10,89,output,locked=True)
        write_files(parent,[(big,32*MIB,113)])
        children,capture=session.fork(parent,2,'pinned-compact')
        assert capture_metadata(capture)['sealed']['compaction']
        pinned=capture['idax']['pinned_retired_bindings']
        assert old_keys<={(b['device'],b['inode']) for b in pinned},pinned
        assert capture['idax'].get('drain_skipped_pinned',0)>0,capture['idax']
        time.sleep(.5);assert all(Path(p).is_file() for p in old_paths)
        for instance in [parent,*children]:
            private_command(instance,'check');check_file(instance,small,16<<10,89)
        for child in children:session.delete(child)
        private_command(parent,'stop')
        children,after=session.fork(parent,2,'after-unlock')
        assert old_keys.isdisjoint({(b['device'],b['inode']) for b in after['idax']['pinned_retired_bindings']})
        sharing(children,small,16<<10,89,output,'after-unlock-small',session.base_inodes)
        wait_inodes_removed(old_keys,output)
        record.update(pinned_before=pinned,drain_before=capture['idax'],drain_after=after['idax'],
            private_cow_bytes_preserved=True,gup_pinned_mapping_preserved=True,
            mlock_is_noop_for_mixedmap=True,unlinked_after_unlock=True,passed=True)
    except Exception as error:
        record['error']=repr(error)
        for n,instance in enumerate(session.owned):
            try:(output/f'failure-private-{n}.txt').write_text(p4.cli('exec',instance['sid'],'--','sh','-c',
                'cat /run/idax-private.log /run/idax-private-smaps; cat /run/idax-private-result'))
            except Exception:pass
        raise
    finally:session.close()
    return record


def correctness():
    select_task('xarray-6992')
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    root=ROOT/'results/runs'/('p3-compact-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));root.mkdir(parents=True)
    report=dict(phase='P3-Compact',passed=False,run=str(root.relative_to(ROOT)),runs=[])
    try:
        warm=root/'warm';warm.mkdir();p4.warm('idax',warm)
        for old in (False,True):
            p4.clear_owned_snapshots()
            output=root/('C2' if old else 'C1');output.mkdir()
            row=residual_case(output,old);report['runs'].append(row)
            print(json.dumps(dict(case=row['case'],passed=row['passed'],compact=row['compaction'],gc_reclaimed_bytes=row['gc_reclaimed_bytes'])),flush=True)
        p4.clear_owned_snapshots();output=root/'C3';output.mkdir()
        report['runs'].append(pinned_case(output))
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:
        save(root/'result.json',report);save(ROOT/'results/p4.json',report)


def generations(output,number,variant,budget=24):
    configure(output,gc=variant!='off',compact='auto' if variant=='compact' else 'off',budget=budget,interval=1000)
    session=Session(output,number)
    record=session.record
    record.update(variant=variant,generation_count=12,generations=[],slot_budget=budget,
        gc_budget=64,gc_interval_ms=1000,quiet_interval_seconds=3,
        write_semantics='in-place overwrite of hot and alternating slots; retain one new 16 KiB file per generation')
    try:
        parent=session.start()
        previous_gc_pass=0
        for generation in range(1,13):
            value=1+generation*17%251
            write_files(parent,[('/testbed/idax-hot.bin',16*MIB,value),
                (f'/testbed/idax-slot-{generation%2}.bin',16*MIB,value),
                (f'/testbed/idax-meta-{generation}.bin',16<<10,value)])
            children,capture=session.fork(parent,2,f'g{generation}')
            shared=sharing(children,'/testbed/idax-hot.bin',16*MIB,value,output,f'g{generation}-hot',session.base_inodes)
            for old in (1,generation):check_file(children[0],f'/testbed/idax-meta-{old}.bin',16<<10,1+old*17%251)
            metadata=capture_metadata(capture)
            root=root_of(children[0])
            ready=session.observe([parent,*children],f'g{generation}-ready')
            session.delete(parent);session.delete(children[1]);parent=children[0]
            time.sleep(3)
            settled=session.observe([parent],f'g{generation}-retired')
            rows=gc_rows(output)
            recent=rows[previous_gc_pass:];previous_gc_pass=len(rows)
            live_sources=sum(s is not None for s in root['sources']);live_nodes=sum(s is not None for s in root['nodes'])
            if variant=='compact':assert live_sources<budget and live_nodes<budget,(generation,live_sources,live_nodes)
            row=dict(generation=generation,fork_ns=record['fork_ns'][-1],capture_ns=capture['capture_ns'],
                prepare_ns=capture['prepare_ns'],save_ns=capture['save_ns'],compaction=metadata['sealed'].get('compaction'),
                drain={k:v for k,v in capture['idax'].items() if k.startswith(('drain_','pinned_retired','retired_bindings'))},
                live_sources=live_sources,live_nodes=live_nodes,source_sectors=root['source_sectors'],
                source_bytes=[s['bytes'] if s else 0 for s in root['sources']],
                native_disk=native_usage(session.base_inodes),total_disk=disk_usage(),
                ready_pfn_bytes=ready['physical_union_bytes'],retired_pfn_bytes=settled['physical_union_bytes'],
                sharing=shared,gc_removed_bytes=sum(r['removed_bytes'] for r in rows),
                gc_reclaimed_bytes=sum(r['reclaimed_disk_blocks_bytes'] for r in rows),gc_passes=len(rows))
            row.update(gc_step_median_ns=statistics.median(r['elapsed_ns'] for r in recent) if recent else 0,
                gc_step_max_ns=max((r['elapsed_ns'] for r in recent),default=0),
                gc_live_root_hits=sum(r['pinned_by_live_root_count'] for r in recent),
                gc_binding_hits=sum(r['pinned_by_binding_ref_count'] for r in recent))
            record['generations'].append(row);save(output/'progress.json',record)
            print(json.dumps(dict(event='F2-generation',variant=variant,round=number,**row)),flush=True)
        if variant=='compact':
            count=sum(bool(r['compaction']) for r in record['generations'])
            assert count>=3,(budget,count)
        finish_record(record,session.cgroup);record['passed']=True
    except Exception as error:
        record['error']=repr(error);raise
    finally:
        session.close()
    return record


def generation_matrix(budget=24):
    select_task('xarray-6992')
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    name='f4' if budget==4 else 'f2'
    root=ROOT/'results/runs'/(name+'-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));root.mkdir(parents=True)
    report=dict(phase=name.upper(),passed=False,run=str(root.relative_to(ROOT)),runs=[])
    try:
        warm=root/'warm';warm.mkdir();p4.warm('idax',warm)
        for number in ((1,) if budget==4 else (1,2)):
            variants=('compact',) if budget==4 else (('off','gc','compact') if number==1 else ('compact','gc','off'))
            for variant in variants:
                p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                output=root/f'r{number}-{variant}';output.mkdir()
                report['runs'].append(generations(output,number,variant,budget));save(root/'result.json',report)
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:
        save(root/'result.json',report);save(ROOT/'results/p4.json',report)


def tradeoff(output,number,selective):
    configure(output,selective=selective,interval=1000)
    session=Session(output,number)
    record=session.record
    record.update(variant='selective' if selective else 'full-suffix',gc_budget=64,gc_interval_ms=1000)
    try:
        parent=session.start()
        names=['/testbed/idax-hot-a.bin','/testbed/idax-hot-b.bin',
               '/testbed/idax-frag-a.bin','/testbed/idax-frag-b.bin']
        body_keys=[];body_slots=[]
        for n,name in enumerate(names):
            files=[(name,32*MIB,41+n)]
            if n>=2:files.append((f'/testbed/idax-residual-{n}.bin',32<<10,91+n))
            write_files(parent,files)
            children,capture=session.fork(parent,1,f'layer-{n}')
            evidence=sharing(children,name,32*MIB,41+n,output,f'layer-{n}',session.base_inodes)
            keys={tuple(k) for k in evidence['source_inodes']};assert len(keys)==1
            body_keys.append(keys)
            root=root_of(parent)
            slots=[i for i,s in enumerate(root['sources']) if s and
                (Path(s['path']).stat().st_dev,Path(s['path']).stat().st_ino) in keys]
            assert len(slots)==1;body_slots.append(slots[0])
            if n<2:assert root['source_sectors'][slots[0]]*512/root['sources'][slots[0]]['bytes']>.95
            if n==3:old=children[0]
            else:session.delete(children[0])
        for n in range(2):sharing([old],names[n],32*MIB,41+n,output,f'old-hot-{n}',session.base_inodes)
        write_files(parent,[(names[2],32*MIB,133),(names[3],32*MIB,134)])
        children,capture=session.fork(parent,2,'compact-fragments')
        metadata=capture_metadata(capture);compact=metadata['sealed'].get('compaction')
        assert compact and compact['plan']['reason']=='low-liveness'
        selected=set(compact['plan']['selected'])
        assert set(body_slots[2:])<=selected
        if selective:assert selected.isdisjoint(body_slots[:2])
        else:assert set(body_slots)<=selected
        hot=[]
        for n in range(2):
            shared=sharing(children,names[n],32*MIB,41+n,output,f'new-hot-{n}',session.base_inodes)
            old_pages=json.loads((output/f'old-hot-{n}-0.json').read_text())['pages']
            new_pages=json.loads((output/f'new-hot-{n}-0.json').read_text())['pages']
            shared_old=sum(a['host_pfn']==b['host_pfn'] for a,b in zip(old_pages,new_pages))
            assert shared_old==(8192 if selective else 0),(selective,n,shared_old)
            union={p['host_pfn'] for p in old_pages+new_pages}
            hot.append(dict(file=names[n],new_children=shared,shared_with_old_pages=shared_old,
                old_new_pfn_union_bytes=len(union)*4096,duplicate_bytes=(len(union)-8192)*4096))
        for n in range(2,4):
            check_file(old,names[n],32*MIB,41+n)
            check_file(parent,f'/testbed/idax-residual-{n}.bin',32<<10,91+n)
            sharing(children,f'/testbed/idax-residual-{n}.bin',32<<10,91+n,output,f'new-residual-{n}',session.base_inodes)
            sharing(children,names[n],32*MIB,131+n,output,f'new-fragment-{n}',session.base_inodes)
        record.update(compaction=compact,capture=capture,hot_layers=hot,
            hot_duplicate_bytes=sum(r['duplicate_bytes'] for r in hot),
            disk_with_old_sibling=native_usage(session.base_inodes))
        coexist=session.observe([old,*children], 'old-and-new-coexist')
        record['coexist_pfn_bytes']=coexist['physical_union_bytes']
        retired=set().union(*(body_keys[2:] if selective else body_keys))
        assert retired.isdisjoint(identities(root_of(parent)))
        session.delete(old)
        wait_inodes_removed(retired,output,seconds=20)
        time.sleep(3)
        record['disk_after_old_exit']=native_usage(session.base_inodes)
        record['after_old_exit_pfn_bytes']=session.observe(children,'new-children-after-old-exit')['physical_union_bytes']
        record['retired_source_inodes']=sorted(retired)
        record['old_branch_bytes_unchanged']=True
        record['passed']=True
    except Exception as error:
        record['error']=repr(error);raise
    finally:
        session.close()
    return record


def tradeoff_matrix():
    select_task('xarray-6992')
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    root=ROOT/'results/runs'/('f3-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));root.mkdir(parents=True)
    report=dict(phase='F3',passed=False,run=str(root.relative_to(ROOT)),runs=[])
    try:
        warm=root/'warm';warm.mkdir();p4.warm('idax',warm)
        for number in (1,2):
            for selective in ((True,False) if number==1 else (False,True)):
                p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                output=root/(f'r{number}-'+('selective' if selective else 'full-suffix'))
                output.mkdir()
                row=tradeoff(output,number,selective);report['runs'].append(row);save(root/'result.json',report)
                print(json.dumps(dict(event='F3',round=number,variant=row['variant'],passed=row['passed'],
                    hot_duplicate_bytes=row['hot_duplicate_bytes'],compaction=row['compaction'])),flush=True)
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:
        save(root/'result.json',report);save(ROOT/'results/p4.json',report)

