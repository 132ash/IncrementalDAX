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


def atomic(path, value):
    pending=path.with_suffix('.pending')
    with pending.open('w') as stream:
        json.dump(value,stream);stream.flush();os.fsync(stream.fileno())
    pending.replace(path)
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def identity(path):
    stat=Path(path).stat()
    return [stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns]


def clone_bundle(metadata,destination):
    """Give each branch owned hardlinks, including sources from older tokens."""
    saved=json.loads(Path(metadata).read_text())
    root=json.loads(Path(saved['root']).read_text())
    destination.mkdir();links={}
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
    saved['root']=str(destination/'root.json');atomic(Path(saved['root']),root)
    saved['image']=str(destination/'image.json')
    atomic(Path(saved['image']),dict(lowers=[],upper={},nativeIndex=saved['root'],idaxMetadata=str(destination/'idax.json')))
    atomic(destination/'idax.json',saved)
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
        self.device=self.work/'idax.sock';self.vsock=self.work/'idax.vsock'
        self.saved=None
        if config.get('restore'):
            with span(self.work, 'broker_clone_bundle'):
                self.saved=clone_bundle(config['restore'],self.work/'idax-restored')
            self.last_root=Path(self.saved['root'])
            self.bindings=self.saved['bindings']
        else:self.last_root=cached_base(config)
        with span(self.work, 'broker_native_init'):
            subprocess.run([config['native'],'native-init-hybrid',str(self.native_dir),str(config['size']),'--block-root',str(self.last_root)],check=True)
        self.log=(self.work/'native.log').open('wb')
        self.child=subprocess.Popen([config['native'],'native-serve',str(self.native_dir),'1'],stdout=self.log,stderr=subprocess.STDOUT)
        deadline=time.monotonic()+30
        while not (self.native_dir/'ublk.json').is_file():
            if self.child.poll() is not None:raise RuntimeError('native process exited; see native.log')
            if time.monotonic()>deadline:raise TimeoutError('native ublk startup')
            time.sleep(.02)
        self.ublk=json.loads((self.native_dir/'ublk.json').read_text())
        self.device_identity=identity(self.ublk['device'])[:2]

    def call_native(self,op,**args):
        return native_call(self.native_dir/'control.sock',op,**args)

    def bind(self,fd,path):
        stat=os.fstat(fd);key=(stat.st_dev,stat.st_ino)
        for binding in self.bindings:
            if (binding['device'],binding['inode'])==key:
                if binding['file_size']!=stat.st_size:raise RuntimeError('immutable source changed size')
                return binding
        offset=max((row['offset']+row['length'] for row in self.bindings),default=0)
        req=dict(op='bind',index=len(self.bindings),generation=1,offset=offset,length=stat.st_size,file_offset=0)
        binding=command(self.device,req,fd)
        binding['path']=str(path)
        self.bindings.append(binding)
        return binding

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
        status=self.guest.call('status')
        if status['frozen']:
            # A restored VSOCK connection has been reset by Firecracker. The
            # guest invalidates that disconnected transaction before this new
            # controller arrives. Revalidation is explicit, after root checks.
            self.guest.call('restore-transaction',tx=tx,root_generation=json.loads(self.last_root.read_text())['generation'])
            self.guest.call('thaw',tx=tx,consistent=True)
        self.tx=None
        return dict(ready=True)

    def capture(self,destination):
        self.connect();self.tx=str(uuid.uuid4());self.captured=None
        destination=Path(destination);destination.mkdir(parents=True,exist_ok=True)
        started=time.monotonic_ns()
        self.guest.call('freeze',tx=self.tx)
        frozen=time.monotonic_ns()
        # Any error from this point is terminal: no partially sealed capture is
        # published and the lifecycle owner stops the VM before releasing I/O.
        self.fault('seal')
        sealed,files=self.call_native('checkpoint')
        for fd in files:os.close(fd)
        root=self.root()
        self.guest.call('root',tx=self.tx,**root)
        self.fault('root')
        rooted=time.monotonic_ns()
        command(self.device,dict(op='eager',enabled=False))
        installed=0;ino=page=0
        handoff_mode=os.environ.get('IDAX_CAPTURE_HANDOFF','on')
        if handoff_mode not in ('on','off'):raise ValueError('IDAX_CAPTURE_HANDOFF must be on or off')
        try:
            while handoff_mode=='on' and ino!=(1<<64)-1:
                result=self.guest.call('ranges',tx=self.tx,ino=ino,page=page)
                groups={}
                for row in result['rows']:
                    key=(row['ino'],row['generation'],row['size'])
                    groups.setdefault(key,[]).append(row['extent'])
                    extent=row['extent']
                    for delta in range(0,extent['length'],16<<20):
                        command(self.device,dict(op='prepare-source',index=extent['binding'],generation=extent['generation'],
                            offset=extent['offset']+delta,length=min(16<<20,extent['length']-delta)))
                rows=[dict(ino=k[0],generation=k[1],size=k[2],extents=v) for k,v in groups.items()]
                if rows:
                    installed+=self.guest.call('handoff',tx=self.tx,rows=rows,epoch=result['epoch'])['installed']
                if (ino,page)==(result['ino'],result['page']):raise RuntimeError('range cursor stalled')
                ino,page=result['ino'],result['page']
        finally:command(self.device,dict(op='eager',enabled=True))
        handed=time.monotonic_ns()
        reuse=None
        if (self.work/'idax-capture-probe').exists():
            reuse=json.loads((self.work/'idax-capture-probe').read_text())
            self.guest.call('prepare-reuse',tx=self.tx,bytes=64<<20)
        self.guest.call('report-free',tx=self.tx)
        reuse_result=self.guest.call('reuse',tx=self.tx,bytes=reuse['bytes']) if reuse else None
        bundle=destination/'idax';bundle.mkdir()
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
        root_path=bundle/'root.json';atomic(root_path,root_value)
        image=bundle/'image.json';atomic(image,dict(lowers=[],upper={},nativeIndex=str(root_path),idaxMetadata=str(bundle/'idax.json')))
        metadata=dict(version=1,root=str(root_path),bindings=bindings,tx=self.tx,
            image=str(image),image_bytes=self.config['size'],sealed=sealed,
            reuse_probe=reuse_result,
            metrics=dict(freeze_ns=frozen-started,seal_root_ns=rooted-frozen,handoff_ns=handed-rooted,installed_pages=installed,
                handoff_enabled=handoff_mode=='on'))
        atomic(bundle/'idax.json',metadata)
        self.captured=metadata
        return dict(metadata=str(bundle/'idax.json'),image=str(image),**metadata['metrics'])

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
