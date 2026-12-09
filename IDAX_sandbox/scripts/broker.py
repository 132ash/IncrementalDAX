#!/usr/bin/env python3
"""Per-sandbox native process and IDAX capture controller (internal only).

All source FDs cross the VMM boundary through SCM_RIGHTS. A live guest
connection owns a freeze transaction. Errors after freeze are terminal unless
the controller explicitly established a consistent rollback.
"""
import array
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import uuid

from control import Guest, command
from fork_timing import span


class Preparation:
    """One bounded worker; avoid importing a general executor in every broker."""
    def __init__(self, function, hints):
        import threading
        self.value=None;self.error=None
        def run():
            try:self.value=function(hints)
            except BaseException as error:self.error=error
        self.thread=threading.Thread(target=run,name='idax-prepare')
        self.thread.start()

    def result(self):
        self.thread.join()
        if self.error is not None:raise self.error
        return self.value


def enabled(name, default='on'):
    value=os.environ.get(name,default)
    if value not in ('on','off'):raise ValueError(name+' must be on or off')
    return value=='on'


def atomic(path, value):
    pending=path.with_suffix('.pending')
    with pending.open('w') as stream:
        json.dump(value,stream);stream.flush();os.fsync(stream.fileno())
    pending.replace(path)
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def publish_json(entries):
    """Publish an unpublished bundle; the last entry is its commit marker.

    All files reach stable storage before any rename. Readers only discover
    the bundle through idax.json and the outer capture transaction. A failed
    publication never returns a usable bundle to AgentENV.
    """
    if not enabled('IDAX_BUNDLE_BATCH_SYNC'):
        for path,value in entries:atomic(path,value)
        return
    parents={path.parent for path,_ in entries}
    if len(parents)!=1:raise ValueError('bundle entries must share a directory')
    pending=[]
    try:
        for path,value in entries:
            temporary=path.with_suffix('.pending');pending.append(temporary)
            with temporary.open('w') as stream:
                json.dump(value,stream);stream.flush();os.fsync(stream.fileno())
        for temporary,(path,_) in zip(pending,entries):temporary.replace(path)
        fd=os.open(next(iter(parents)),os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:
        for temporary in pending:temporary.unlink(missing_ok=True)


def identity(path):
    stat=Path(path).stat()
    return [stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns]


def copy_private_upper(upper, destination):
    import shutil
    result = dict(upper)
    for key in ('data', 'index'):
        source = Path(upper[key]); before = identity(source)
        target = destination / ('private-upper.' + key)
        with source.open('rb') as src, target.open('xb') as dst:
            shutil.copyfileobj(src, dst)
            dst.flush(); os.fchmod(dst.fileno(), 0o444); os.fsync(dst.fileno())
        if identity(source) != before:
            raise RuntimeError('private upper changed while copying')
        result[key] = str(target)
    return result


def clone_bundle(metadata,destination):
    """Give each branch owned hardlinks, including sources from older tokens."""
    saved=json.loads(Path(metadata).read_text())
    root=json.loads(Path(saved['root']).read_text())
    destination.mkdir();destination=destination.resolve();links={}
    for binding in saved['bindings']:
        source=Path(binding['path']);st=source.stat()
        if [st.st_dev,st.st_ino,st.st_size]!=[binding['device'],binding['inode'],binding['file_size']]:
            raise RuntimeError('restored immutable source identity changed')
        target=destination/f"source-{st.st_dev}-{st.st_ino}"
        os.link(source,target)
        links[str(source)]=str(target);binding['path']=str(target)
    for kind in ('sources','nodes'):
        for source in root[kind]:
            if source:source['path']=links[source['path']]
    saved['root']=str(destination/'root.json')
    saved['image']=str(destination/'image.json')
    upper = copy_private_upper(saved['private_upper'], destination) if 'private_upper' in saved else {}
    if upper:saved['private_upper'] = upper
    publish_json([(Path(saved['root']),root),
        (Path(saved['image']),dict(lowers=[],upper=upper,nativeIndex=saved['root'],idaxMetadata=str(destination/'idax.json'))),
        (destination/'idax.json',saved)])
    return saved


def native_call(path, operation, **args):
    files=[]
    try:
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(120);stream.connect(str(path))
            stream.sendall((json.dumps(dict(operation=operation,**args))+'\n').encode())
            data=b''
            while not data.endswith(b'\n'):
                part,ancillary,flags,_=stream.recvmsg(262144,socket.CMSG_SPACE(253*4),socket.MSG_CMSG_CLOEXEC)
                for level,kind,raw in ancillary:
                    if level==socket.SOL_SOCKET and kind==socket.SCM_RIGHTS:
                        fds=array.array('i');fds.frombytes(raw[:len(raw)//4*4]);files.extend(fds)
                if flags&socket.MSG_CTRUNC:raise RuntimeError('truncated native FD batch')
                if not part:raise EOFError('native controller closed')
                data+=part
                if len(data)>8<<20:raise ValueError('native response bound')
            result=json.loads(data)
            if 'error' in result:raise RuntimeError(result['error'])
            return result,files
    except BaseException:
        for fd in files:os.close(fd)
        raise


def cached_base(config):
    cache=Path(config['cache']);cache.mkdir(parents=True,exist_ok=True)
    with (cache/'cache.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        image=Path(config['image']);value=json.loads(image.read_text())
        # The cache key is the ordered local inode identities, not a content hash.
        paths=[image]+[Path(row['file']) for row in value['lowers']]
        if any(not p.is_absolute() for p in paths):raise ValueError('base cache needs resolved local layer paths')
        key={'files':[dict(path=str(p),identity=identity(p)) for p in paths],'size':config['size']}
        catalog_path=cache/'catalog.json'
        catalog=json.loads(catalog_path.read_text()) if catalog_path.exists() else []
        for row in catalog:
            if row['key']==key:
                root=Path(row['root'])
                if not root.is_file():raise RuntimeError('cached native root disappeared')
                return root
        destination=cache/('base-'+str(uuid.uuid4()))
        process=subprocess.run([config['native'],'materialize',config['global'],str(image),str(destination),str(config['size'])],
            capture_output=True,text=True,check=True)
        result=json.loads(process.stdout)
        catalog.append(dict(key=key,**result))
        atomic(catalog_path,catalog)
        return Path(result['root'])


class Broker:
    def __init__(self, config):
        self.config=config;self.work=Path(config['work']);self.native_dir=self.work/'native'
        self.child=None;self.guest=None;self.tx=None;self.bindings=[];self.last_root=None;self.root_payload=None
        self.captured=None;self.terminal=False
        self.binding_generations={}
        self.device=self.work/'idax.sock';self.vsock=self.work/'idax.vsock'
        self.saved=None
        if config.get('restore'):
            with span(self.work, 'broker_clone_bundle'):
                self.saved=clone_bundle(config['restore'],self.work/'idax-restored')
            self.last_root=Path(self.saved['root'])
            self.bindings=self.saved['bindings']
            self.binding_generations={int(k):v for k,v in self.saved.get('binding_generations',{}).items()}
            for b in self.bindings:self.binding_generations[b['index']]=b['generation']
        else:self.last_root=cached_base(config)
        if not enabled('IDAX_INCREMENTAL_SEAL') and any(json.loads(self.last_root.read_text())['sources'][1:]):
            raise RuntimeError('Static-DAX permits only base source slot 0')
        with span(self.work, 'broker_native_init'):
            subprocess.run([config['native'],'native-init-hybrid',str(self.native_dir),str(config['size']),'--block-root',str(self.last_root)],check=True)
            if self.saved and 'private_upper' in self.saved:
                import shutil
                if enabled('IDAX_INCREMENTAL_SEAL'):
                    raise RuntimeError('Static-DAX snapshot requires IDAX_INCREMENTAL_SEAL=off')
                image = json.loads((self.native_dir/'image.json').read_text())
                for key in ('data', 'index'):
                    target = Path(image['upper'][key])
                    if target.parent != self.native_dir:raise ValueError('upper outside native directory')
                    shutil.copyfile(self.saved['private_upper'][key], target)
                    target.chmod(0o644)
        self.log=(self.work/'native.log').open('wb')
        queues=int(os.environ.get('IDAX_NATIVE_QUEUES','1'))
        if not 1<=queues<=16:raise ValueError('IDAX_NATIVE_QUEUES must be 1..=16')
        serve_started=time.monotonic_ns()
        self.child=subprocess.Popen([config['native'],'native-serve',str(self.native_dir),str(queues)],stdout=self.log,stderr=subprocess.STDOUT)
        deadline=time.monotonic()+30
        fast_poll=enabled('IDAX_BROKER_READY_POLL');delay=.001 if fast_poll else .02
        while not (self.native_dir/'ublk.json').is_file():
            if self.child.poll() is not None:raise RuntimeError('native process exited; see native.log')
            if time.monotonic()>deadline:raise TimeoutError('native ublk startup')
            time.sleep(delay)
            if fast_poll:delay=min(delay*2,.008)
        self.ublk=json.loads((self.native_dir/'ublk.json').read_text())
        self.device_identity=identity(self.ublk['device'])[:2]
        with span(self.work,'broker_native_ready') as timing:
            timing.update(native_ready_ns=time.monotonic_ns()-serve_started,queues=queues,fast_poll=fast_poll)

    def call_native(self,op,**args):
        return native_call(self.native_dir/'control.sock',op,**args)

    def bind(self,fd,path):
        stat=os.fstat(fd);key=(stat.st_dev,stat.st_ino)
        for binding in self.bindings:
            if (binding['device'],binding['inode'])==key:
                if binding['file_size']!=stat.st_size:raise RuntimeError('immutable source changed size')
                return binding
        used={row['index'] for row in self.bindings}
        index=next((n for n in range(1024) if n not in used),None)
        if index is None:raise RuntimeError('IDAX binding slots exhausted')
        offset=0
        for row in sorted(self.bindings,key=lambda r:r['offset']):
            if offset+stat.st_size<=row['offset']:break
            offset=max(offset,row['offset']+row['length'])
        generation=self.binding_generations.get(index,0)+1
        req=dict(op='bind',index=index,generation=generation,offset=offset,length=stat.st_size,file_offset=0)
        # SCM_RIGHTS shares this open file description with the VMM. The
        # shared lease remains held after our descriptor is closed.
        fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        binding=command(self.device,req,fd)
        binding['path']=str(path)
        self.bindings.append(binding)
        self.binding_generations[index]=generation
        return binding

    def retire_bindings(self):
        metrics=dict(retired_bindings_released=0,pinned_retired_bindings=[])
        if not enabled('IDAX_RETIRED_BINDINGS'):return metrics
        root=json.loads(self.last_root.read_text())
        active={tuple(identity(row['path'])[:2]) for kind in ('sources','nodes') for row in root[kind] if row}
        retired=[b for b in self.bindings if (b['device'],b['inode']) not in active]
        if not retired:return metrics
        states=command(self.device,dict(op='query',bindings_only=True))['bindings']
        states={b['index']:b for b in states if b}
        keep=[]
        for b in self.bindings:
            current=states[b['index']]
            if current['generation']!=b['generation']:raise RuntimeError('binding generation changed')
            b['refs']=current['refs']
            if (b['device'],b['inode']) in active:keep.append(b);continue
            if current['refs']:
                metrics['pinned_retired_bindings'].append(dict(index=b['index'],generation=b['generation'],
                    refs=current['refs'],file_size=b['file_size'],device=b['device'],inode=b['inode']))
                keep.append(b);continue
            command(self.device,dict(op='release',index=b['index'],generation=b['generation']))
            metrics['retired_bindings_released']+=1
        self.bindings=keep
        return metrics

    def root(self):
        sources=[];mutable=[];cursor=mutable_cursor=0
        while True:
            value,files=self.call_native('block-root',cursor=cursor,mutable_cursor=mutable_cursor)
            try:
                for source in value['sources']:
                    kind=0 if source['kind']=='body' else 1
                    path=value['root']['sources' if kind==0 else 'nodes'][source['slot']]['path']
                    binding=self.bind(files[source['descriptor']],path)
                    sources.append(dict(kind=kind,slot=source['slot'],offset=binding['offset'],length=binding['length'],binding=binding['index'],generation=binding['generation']))
                mutable.extend(value['mutable'])
            finally:
                for fd in files:os.close(fd)
            if value['complete'] and value['mutable_complete']:break
            cursor=value['cursor'];mutable_cursor=value['mutable_cursor']
        self.last_root=Path(value['path'])
        self.root_payload=dict(root=value['root'],sources=sources,mutable=mutable)
        return self.root_payload

    def connect(self, *, reconnect=False):
        if self.guest:return
        with span(self.work, 'broker_vsock_connect') as timing:
            self.connect_inner(timing, reconnect)

    def connect_inner(self, timing, reconnect):
        deadline=time.monotonic()+30
        policy=os.environ.get('IDAX_VSOCK_RECONNECT','fast') if reconnect else 'legacy'
        if policy not in ('legacy','fast'):raise ValueError('IDAX_VSOCK_RECONNECT must be legacy or fast')
        fast=policy=='fast'
        attempt_timeout=.02
        delay=.002
        timing.update(attempts=0,policy=policy,failures=[])
        while True:
            timing['attempts']+=1
            started=time.monotonic_ns();stage='handshake'
            try:
                budget=min(attempt_timeout,max(.001,deadline-time.monotonic())) if fast else 2
                self.guest=Guest(self.vsock,connect_timeout=budget)
                stage='status'
                # A new connection may race the guest's queued VSOCK reset.
                # Retry a complete handshake/status, without changing freeze
                # validity or thawing on timeout.
                self.guest.stream.settimeout(budget if fast else 1)
                self.guest.call('status')
                self.guest.stream.settimeout(30)
                return
            except (OSError,ValueError,RuntimeError,EOFError) as error:
                timing['failures'].append(dict(attempt=timing['attempts'],stage=stage,
                    error=type(error).__name__,elapsed_ns=time.monotonic_ns()-started))
                if self.guest:self.guest.close();self.guest=None
                if time.monotonic()>deadline:raise
                time.sleep(min(delay, max(0,deadline-time.monotonic())) if fast else .05)
                if fast:
                    attempt_timeout=min(attempt_timeout*2,.25)
                    delay=min(delay*2,.02)

    def fresh(self):
        self.connect();self.tx=str(uuid.uuid4())
        self.guest.call('freeze',tx=self.tx)
        self.guest.call('root',tx=self.tx,**self.root())
        self.guest.call('thaw',tx=self.tx,consistent=True);self.tx=None
        return dict(ready=True,published_file_records=0)

    def prepare_restore(self):
        with span(self.work, 'child_bind_sources', sources=len(self.bindings)):
            for binding in self.bindings:
                with open(binding['path'],'rb') as stream:
                    fcntl.flock(stream.fileno(),fcntl.LOCK_SH|fcntl.LOCK_NB)
                    command(self.device,dict(binding,op='bind'),stream.fileno())
        with span(self.work, 'child_restore_windows') as timing:
            # Keep all VMA/hint metadata, but only prepare a small portion of
            # previously accessed ranges synchronously. Remaining EPT entries
            # fault on demand through the unchanged KVM source-hint path.
            budget=int(os.environ.get('IDAX_RESTORE_PREFAULT_BYTES',str(128<<10)))
            result=command(self.device,dict(op='restore-ready',prefault_budget_bytes=budget))
            timing.update(result)
            return result

    def thaw(self):
        # Firecracker prepares VSOCK for save by injecting a transport reset,
        # including in the parent. Reconnect only after the complete capture;
        # the helper explicitly revalidates the sealed root/transaction below.
        if self.guest:self.guest.close();self.guest=None
        self.connect(reconnect=True)
        tx=self.tx or (self.saved and self.saved['tx'])
        deadline=time.monotonic()+30
        while True:
            try:
                status=self.guest.call('status')
                break
            except (OSError,EOFError):
                # A queued save-time transport reset can arrive after the
                # connect handshake's first status response. Retry only this
                # read-only check; transaction revalidation/thaw stay explicit.
                self.guest.close();self.guest=None
                if time.monotonic()>=deadline:raise
                self.connect(reconnect=True)
        if status['frozen']:
            # A restored VSOCK connection has been reset by Firecracker. The
            # guest invalidates that disconnected transaction before this new
            # controller arrives. Revalidation is explicit, after root checks.
            self.guest.call('restore-transaction',tx=tx,root_generation=json.loads(self.last_root.read_text())['generation'])
            self.guest.call('thaw',tx=tx,consistent=True)
        self.tx=None
        return dict(ready=True,**self.retire_bindings(),live_bindings=self.bindings)

    def capture(self,destination):
        connect_started=time.monotonic_ns()
        self.connect();self.tx=str(uuid.uuid4());self.captured=None
        detail=dict(pre_freeze_connect_ns=time.monotonic_ns()-connect_started)
        destination=Path(destination);destination.mkdir(parents=True,exist_ok=True)
        observing=bool(os.environ.get('IDAX_FORK_TIMELINE'))
        if observing:detail['native_before_freeze']=self.call_native('metrics')[0]
        started=time.monotonic_ns()
        detail.update(self.guest.call('freeze',tx=self.tx,pre_sync=enabled('IDAX_PRE_FREEZE_SYNC','off')))
        frozen=time.monotonic_ns()
        if observing:detail['native_after_freeze']=self.call_native('metrics')[0]
        # Any error from this point is terminal: no partially sealed capture is
        # published and the lifecycle owner stops the VM before releasing I/O.
        self.fault('seal')
        incremental=enabled('IDAX_INCREMENTAL_SEAL')
        tick=time.monotonic_ns();sealed,files=self.call_native('checkpoint' if incremental else 'flush')
        detail['incremental_seal']=incremental
        for fd in files:os.close(fd)
        detail['native_checkpoint_ns']=time.monotonic_ns()-tick
        tick=time.monotonic_ns();root=self.root()
        detail['broker_root_ns']=time.monotonic_ns()-tick
        tick=time.monotonic_ns();self.guest.call('root',tx=self.tx,**root)
        detail['guest_root_ns']=time.monotonic_ns()-tick
        self.fault('root')
        rooted=time.monotonic_ns()
        command(self.device,dict(op='eager',enabled=False))
        installed=0;ino=page=0
        handoff=incremental and enabled('IDAX_CAPTURE_HANDOFF');batch=enabled('IDAX_HANDOFF_BATCH')
        detail.update(ranges_vsock_ns=0,ranges_calls=0,range_rows=0,ranges_ioctl_ns=0,
            prepare_source_rpc_ns=0,prepare_source_calls=0,source_ioctl_ns=0,hints_update_ns=0,
            source_ioctl_count=0,guest_handoff_ns=0,guest_handoff_ioctl_ns=0,handoff_calls=0,
            handoff_batch=batch)
        def prepare(hints):
            measured=dict(prepare_source_rpc_ns=0,prepare_source_calls=0,source_ioctl_ns=0,
                hints_update_ns=0,source_ioctl_count=0)
            requests=([dict(op='prepare-source-batch',hints=hints[i:i+1024]) for i in range(0,len(hints),1024)]
                if batch else [dict(op='prepare-source',**h) for h in hints])
            for request in requests:
                tick=time.monotonic_ns();reply=command(self.device,request)
                measured['prepare_source_rpc_ns']+=time.monotonic_ns()-tick
                measured['prepare_source_calls']+=1
                for key,field in (('source_ioctl_ns','ioctl_ns'),('hints_update_ns','hints_update_ns'),('source_ioctl_count','ioctl_count')):
                    measured[key]+=reply.get(field,0)
            return measured
        pending=None
        def finish_prepare():
            nonlocal pending
            if pending is not None:
                measured=pending.result();pending=None
                for key,value in measured.items():detail[key]+=value
        try:
            while handoff and ino!=(1<<64)-1:
                tick=time.monotonic_ns()
                result=self.guest.call('ranges',tx=self.tx,ino=ino,page=page,limit=1024 if batch else 256)
                detail['ranges_vsock_ns']+=time.monotonic_ns()-tick
                detail['ranges_calls']+=1;detail['range_rows']+=len(result['rows'])
                detail['ranges_ioctl_ns']+=result.get('ioctl_ns',0)
                groups={};hints=[]
                for row in result['rows']:
                    key=(row['ino'],row['generation'],row['size'])
                    groups.setdefault(key,[]).append(row['extent'])
                    extent=row['extent']
                    for delta in range(0,extent['length'],16<<20):
                        hints.append(dict(index=extent['binding'],generation=extent['generation'],
                            offset=extent['offset']+delta,length=min(16<<20,extent['length']-delta)))
                rows=[dict(ino=k[0],generation=k[1],size=k[2],extents=v) for k,v in groups.items()]
                finish_prepare()  # Bound outstanding work to one ranges batch.
                if hints:
                    if batch:pending=Preparation(prepare,hints)
                    else:
                        for key,value in prepare(hints).items():detail[key]+=value
                if rows:
                    tick=time.monotonic_ns()
                    reply=self.guest.call('handoff',tx=self.tx,rows=rows,epoch=result['epoch'])
                    installed+=reply['installed'];detail['handoff_calls']+=1
                    detail['guest_handoff_ns']+=time.monotonic_ns()-tick
                    detail['guest_handoff_ioctl_ns']+=reply.get('ioctl_ns',0)
                if (ino,page)==(result['ino'],result['page']):raise RuntimeError('range cursor stalled')
                ino,page=result['ino'],result['page']
        finally:
            # Never enable eager mappings before preparation is joined. A
            # worker error invalidates the capture just like a guest error.
            try:finish_prepare()
            finally:
                command(self.device,dict(op='eager',enabled=True))
        handed=time.monotonic_ns()
        detail.update(self.retire_bindings())
        if detail['pinned_retired_bindings'] and enabled('IDAX_BINDING_DRAIN'):
            tick=time.monotonic_ns()
            detail.update(drain_visited=0,drain_evicted_pages=0,drain_skipped_pinned=0,
                drain_skipped_dirty=0,drain_catalogs=0,drain_ioctl_ns=0,drain_passes=0,drain_skipped_mlocked_mappings=0)
            # Alias PTEs can keep a previously visited entry busy until their
            # own unmap. A bounded second pass handles that case; true pins
            # retain their binding and are reported, never forcibly released.
            for _ in range(3):
                cursor=0;detail['drain_passes']+=1
                while cursor!=(1<<64)-1:
                    reply=self.guest.call('drain-retired',tx=self.tx,cursor=cursor)
                    for key in ('drain_visited','drain_evicted_pages','drain_skipped_pinned',
                                'drain_skipped_dirty','drain_catalogs','drain_ioctl_ns','drain_skipped_mlocked_mappings'):
                        detail[key]+=reply.get(key,0)
                    if reply['cursor']==cursor:raise RuntimeError('drain cursor stalled')
                    cursor=reply['cursor']
                retired=self.retire_bindings()
                detail['retired_bindings_released']+=retired['retired_bindings_released']
                detail['pinned_retired_bindings']=retired['pinned_retired_bindings']
                if not retired['pinned_retired_bindings']:break
            detail['drain_ns']=time.monotonic_ns()-tick
        reuse=None
        if (self.work/'idax-capture-probe').exists():
            reuse=json.loads((self.work/'idax-capture-probe').read_text())
            self.guest.call('prepare-reuse',tx=self.tx,bytes=64<<20,warm_allocations=3)
        tick=time.monotonic_ns();detail.update(self.guest.call('report-free',tx=self.tx))
        detail['report_free_ns']=time.monotonic_ns()-tick
        reuse_result=self.guest.call('reuse',tx=self.tx,bytes=reuse['bytes']) if reuse else None
        publish_started=time.monotonic_ns()
        bundle=destination/'idax';bundle.mkdir();bundle=bundle.resolve()
        links={};bindings=[]
        for b in self.bindings:
            src=Path(b['path']);dst=bundle/f"source-{b['device']}-{b['inode']}"
            # EXDEV is an error. Never copy immutable source pages here.
            os.link(src,dst)
            if identity(src)[:3]!=identity(dst)[:3]:raise RuntimeError('hardlink identity mismatch')
            links[str(src)]=str(dst)
            bindings.append(dict(b,path=str(dst)))
        root_value=json.loads(self.last_root.read_text())
        for kind in ('sources','nodes'):
            for source in root_value[kind]:
                if source:source['path']=links[source['path']]
        root_path=bundle/'root.json';image=bundle/'image.json'
        metadata=dict(version=1,root=str(root_path),bindings=bindings,tx=self.tx,
            binding_generations=self.binding_generations,
            image=str(image),image_bytes=self.config['size'],sealed=sealed,
            reuse_probe=reuse_result,
            metrics=dict(freeze_ns=frozen-started,seal_root_ns=rooted-frozen,handoff_ns=handed-rooted,installed_pages=installed,
                handoff_enabled=handoff,**detail))
        upper = {} if incremental else copy_private_upper(json.loads((self.native_dir/'image.json').read_text())['upper'], bundle)
        if upper:metadata['private_upper']=upper
        publish_json([(root_path,root_value),
            (image,dict(lowers=[],upper=upper,nativeIndex=str(root_path),idaxMetadata=str(bundle/'idax.json'))),
            (bundle/'idax.json',metadata)])
        metadata['metrics']['bundle_publish_ns']=time.monotonic_ns()-publish_started
        metadata['metrics']['bundle_fsync_count']=4 if enabled('IDAX_BUNDLE_BATCH_SYNC') else 6
        self.captured=metadata
        return dict(metadata=str(bundle/'idax.json'),image=str(image),live_bindings=self.bindings,**metadata['metrics'])

    def fault(self,point):
        marker=self.work/'idax-fault'
        if marker.is_file() and marker.read_text()==point:
            raise RuntimeError('injected capture failure: '+point)

    def dispatch(self,request):
        op=request['op']
        if self.terminal and op!='stop':raise RuntimeError('terminal capture state')
        if op=='fresh':return self.fresh()
        if op=='restore-ready':return self.prepare_restore()
        if op=='thaw':return self.thaw()
        if op=='capture':return self.capture(request['destination'])
        if op=='metrics':return self.call_native('metrics')[0]
        if op=='probe-mmap':
            self.connect()
            return self.guest.call('mmap',path=request['path'])
        if op=='verify-reuse':
            self.connect()
            return self.guest.call('verify-reuse')
        if op=='stop':return dict(stopped=True)
        raise ValueError('unsupported broker operation')

    def close(self):
        forced=False
        if self.guest:self.guest.close();self.guest=None
        if self.child and self.child.poll() is None:
            try:
                _,files=self.call_native('shutdown')
                for fd in files:os.close(fd)
                self.child.wait(timeout=5)
            except Exception:
                self.child.kill();self.child.wait()
                forced=True
        # A clean native shutdown already deletes its device. Never repeat
        # deletion of that numeric id: another sandbox may already reuse it.
        if forced and hasattr(self,'ublk') and Path(self.ublk['device']).exists():
            if identity(self.ublk['device'])[:2]==self.device_identity:
                subprocess.run([self.config['native'],'native-remove',str(self.ublk['id'])],check=True)
        if hasattr(self,'log'):self.log.close()


def main():
    config=json.loads(Path(sys.argv[1]).read_text())
    broker=Broker.__new__(Broker)
    # Partial startup cleanup owns only resources created by this broker.
    broker.child=broker.guest=None;broker.config=config
    def terminate(*_):raise SystemExit(0)
    signal.signal(signal.SIGTERM,terminate)
    try:
        broker.__init__(config)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(Path(config['work'])/'idax-broker.sock'));listener.listen(4)
            atomic(Path(config['work'])/'idax-ready.json',dict(device=broker.ublk['device'],size=config['size']))
            while True:
                stream,_=listener.accept()
                with stream,stream.makefile('rb') as reader:
                    request=None
                    try:
                        request=json.loads(reader.readline(1<<20))
                        result=broker.dispatch(request)
                    except Exception as error:
                        if broker.tx:
                            broker.terminal=True
                            try:broker.guest.call('invalidate',tx=broker.tx)
                            except Exception:pass
                        result=dict(error=f"{request and request.get('op')}: {error}",terminal=broker.terminal)
                    try:stream.sendall((json.dumps(result)+'\n').encode())
                    except OSError:
                        if broker.tx:broker.terminal=True
                    if request and request['op']=='stop':break
    finally:broker.close()


if __name__=='__main__':main()
