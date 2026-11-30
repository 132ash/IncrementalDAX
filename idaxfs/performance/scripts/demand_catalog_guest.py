"""Guest manifest and incremental-layout commands. Inode handles avoid tree walks."""
import ctypes as C
import fcntl
import os
from pathlib import Path
import struct
import time
from array import array
from native_e2_guest import Extent, Install, layout, install, dump_ranges

class Request(C.Structure):
    _fields_=[('fd',C.c_int),('count',C.c_uint),('rows',C.c_uint64),('cursor',C.c_uint64),('flags',C.c_uint64)]
class Record(C.Structure):
    _fields_=[(k,C.c_uint64) for k in ('ino','generation','size','extents','count')]
class Change(C.Structure):
    _fields_=[(k,C.c_uint64) for k in ('ino','generation','first','last')]
class Handle(C.Structure):
    _fields_=[('bytes',C.c_uint),('type',C.c_int),('ino',C.c_uint),('generation',C.c_uint)]

ELIGIBILITY=(0,array('Q'))


class Batch:
    def __init__(self,root):
        self.root=root;self.rootfd=self.control=-1
        self.libc=C.CDLL(None,use_errno=True)
        self.open_handle=self.libc.open_by_handle_at
        self.open_handle.argtypes=[C.c_int,C.POINTER(Handle),C.c_int]
        self.open_handle.restype=C.c_int

    def __enter__(self):
        self.rootfd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
        try:self.control=os.open('/dev/idax-control',os.O_RDONLY|os.O_CLOEXEC)
        except BaseException:
            os.close(self.rootfd);self.rootfd=-1;raise
        return self

    def __exit__(self,*unused):
        for fd in (self.control,self.rootfd):
            if fd>=0:os.close(fd)
        self.control=self.rootfd=-1

    def open(self,row):
        if not all(type(row[k]) is int and 0<=row[k]<=0xffffffff for k in ('ino','generation')):
            raise ValueError('inode identity bounds')
        handle=Handle(8,1,row['ino'],row['generation'])
        fd=self.open_handle(self.rootfd,C.byref(handle),os.O_RDONLY|os.O_CLOEXEC)
        if fd<0:raise OSError(C.get_errno(),os.strerror(C.get_errno()))
        return fd

    def changes(self,accessed=False):
        rows=[];cursor=0
        data=(Change*4096)()
        while True:
            req=Request(self.rootfd,len(data),C.addressof(data),cursor,int(accessed))
            fcntl.ioctl(self.control,0xc0204932,req,True)
            rows.extend({k:getattr(r,k) for k,_ in Change._fields_} for r in data[:req.count])
            if req.count<len(data):break
            if req.cursor<=cursor:raise RuntimeError('catalog cursor did not advance')
            cursor=req.cursor
        return rows

    def ranges(self,fd,flags):
        rows=[];cursor=0;capacity=64
        while True:
            if not hasattr(self,'range_buffer') or len(self.range_buffer)<capacity:
                self.range_buffer=(Extent*capacity)()
            values=self.range_buffer
            request=Install(fd,capacity,C.addressof(values),cursor,flags)
            fcntl.ioctl(self.control,0xc020492e,request,True)
            self.range_calls=getattr(self,'range_calls',0)+1
            self.range_requested_bytes=getattr(self,'range_requested_bytes',0)+capacity*C.sizeof(Extent)
            rows.extend({k:getattr(e,k) for k,_ in Extent._fields_} for e in values[:request.count])
            if request.count<capacity:break
            if request.installed<=cursor:raise ValueError('range cursor did not advance')
            cursor=request.installed
            capacity=min(capacity*4,8192)
        return rows

    def install(self,fd,extents):
        values=(Extent*len(extents))(*(Extent(**e) for e in extents))
        request=Install(fd,len(values),C.addressof(values),0,1)
        fcntl.ioctl(self.control,0xc0204929,request,True)
        data=bytearray(struct.pack('=iIQQ',fd,0,0,0))
        fcntl.ioctl(self.control,0xc018492a,data,True)
        shared,private=struct.unpack_from('=QQ',data,8)
        return dict(installed=request.installed,shared_pages=shared,private_pages=private)


def intersect_extents(extents,resident,size):
    for rows,limit,source in [(extents,size,True),(resident,(size+4095)//4096*4096,False)]:
        previous=0
        for row in rows:
            begin,length=row['logical'],row['length']
            if (type(begin) is not int or type(length) is not int or length<=0 or
                    (begin|length)%4096 or begin<previous or begin+length>limit):
                raise ValueError('ordered page range bounds')
            if source and (not 0<=row['binding']<1024 or row['generation']<=0 or
                    row['offset']<0 or row['offset']%4096 or row['offset']+length>=1<<64):
                raise ValueError('source range bounds')
            previous=begin+length
    result=[];i=j=0
    while i<len(extents) and j<len(resident):
        e=extents[i];r=resident[j]
        end_e=e['logical']+e['length'];end_r=r['logical']+r['length']
        begin=max(e['logical'],r['logical']);end=min(end_e,end_r)
        if begin<end:result.append(dict(e,logical=begin,offset=e['offset']+begin-e['logical'],length=end-begin))
        if end_e<=end_r:i+=1
        else:j+=1
    return result


def layout_fd(fd,size):
    extents=[];cursor=0;unwritten=0;calls=0
    while cursor<size:
        data=bytearray(32+256*56)
        struct.pack_into('=QQIIII',data,0,cursor,size-cursor,1,0,256,0)
        fcntl.ioctl(fd,0xc020660b,data,True);calls+=1
        count=struct.unpack_from('=I',data,20)[0]
        if count>256:raise ValueError('FIEMAP extent count')
        entries=[struct.unpack_from('=QQQQQIIII',data,32+i*56) for i in range(count)]
        if not entries:break
        if any(e[5]&~(1|0x800) for e in entries):
            return dict(bytes=size,extents=[],ordinary_flags=sorted({e[5] for e in entries}),fiemap_calls=calls)
        for e in entries:
            if e[5]&0x800:unwritten+=e[2]
            else:extents.append(dict(logical=e[0],physical=e[1],length=e[2]))
        following=entries[-1][0]+entries[-1][2]
        if following<=cursor:raise ValueError('FIEMAP cursor did not advance')
        cursor=following
        if entries[-1][5]&1:break
    return dict(bytes=size,extents=extents,unwritten_bytes=unwritten,fiemap_calls=calls)


def collect_changes(root, minimum, trained):
    started=time.perf_counter_ns();metrics=dict(handle_open_ns=0,fstat_ns=0,fiemap_ns=0,
        handle_opens=0,fiemap_calls=0,skipped_small=0,stale=0,extents=0)
    result=[]
    with Batch(root) as batch:
        begin=time.perf_counter_ns();rows=batch.changes();metrics['enumeration_ns']=time.perf_counter_ns()-begin
        for row in rows:
            begin=time.perf_counter_ns()
            try:fd=batch.open(row)
            except OSError as error:
                if error.errno!=116:raise
                result.append(dict(row,size=0,extents=[]));metrics['stale']+=1;continue
            finally:metrics['handle_open_ns']+=time.perf_counter_ns()-begin
            metrics['handle_opens']+=1
            try:
                begin=time.perf_counter_ns();st=os.fstat(fd);metrics['fstat_ns']+=time.perf_counter_ns()-begin
                if st.st_ino!=row['ino']:raise ValueError('opened inode identity mismatch')
                key=row['ino']<<32|row['generation'];index=0;end=len(trained)
                while index<end:
                    middle=(index+end)//2
                    if trained[middle]<key:index=middle+1
                    else:end=middle
                eligible=st.st_size>=minimum or (index<len(trained) and trained[index]==key)
                if eligible:
                    begin=time.perf_counter_ns();value=layout_fd(fd,st.st_size)
                    metrics['fiemap_ns']+=time.perf_counter_ns()-begin
                    metrics['fiemap_calls']+=value['fiemap_calls'];extents=value['extents']
                else:extents=[];metrics['skipped_small']+=1
                metrics['extents']+=len(extents)
                result.append(dict(row,size=st.st_size,extents=extents))
            finally:os.close(fd)
    return dict(files=result,elapsed_ns=time.perf_counter_ns()-started,**metrics)



def open_inode(root, row):
    rootfd=os.open(root,os.O_RDONLY)
    try:
        handle=Handle(8,1,row['ino'],row['generation'])
        libc=C.CDLL(None,use_errno=True)
        fd=libc.open_by_handle_at(rootfd,C.byref(handle),os.O_RDONLY)
        if fd<0: raise OSError(C.get_errno(),os.strerror(C.get_errno()))
        return fd
    finally: os.close(rootfd)


def identity(path):
    st=path.stat()
    with path.open('rb') as f:
        data=bytearray(8);fcntl.ioctl(f,0x80087601,data,True)
    return dict(ino=st.st_ino,generation=struct.unpack_from('=I',data)[0],size=st.st_size,mtime_ns=st.st_mtime_ns,ctime_ns=st.st_ctime_ns)


def changes(root, accessed=False):
    rows=[];cursor=0
    with open('/dev/idax-control','rb') as control:
        fd=os.open(root,os.O_RDONLY)
        try:
            while True:
                data=(Change*4096)();req=Request(fd,len(data),C.addressof(data),cursor,int(accessed))
                fcntl.ioctl(control,0xc0204932,req,True)
                rows.extend({k:getattr(r,k) for k,_ in Change._fields_} for r in data[:req.count])
                cursor=req.cursor
                if req.count<len(data):break
        finally:os.close(fd)
    return rows


def command(root, req):
    op=req['operation'].removeprefix('catalog-');started=time.perf_counter_ns()
    if op=='publish' and 'eligibility' in req:
        command(root,dict(operation='catalog-eligibility',**req['eligibility']))
    if op=='eligibility':
        global ELIGIBILITY
        minimum=req['minimum'];trained=req['trained']
        if type(minimum) is not int or not 0<=minimum<1<<63 or len(trained)>8192:
            raise ValueError('catalog eligibility bounds')
        if any(type(k) is not int or not 0<=k<1<<64 for k in trained) or any(a>=b for a,b in zip(trained,trained[1:])):
            raise ValueError('catalog eligibility ordering')
        ELIGIBILITY=(minimum,array('Q',trained))
        return dict(trained=len(trained),bytes=len(trained)*8)
    if op=='registration':
        from native_e2_guest import Install,memmap
        rows=[];cursor=0
        with open('/dev/idax-control','rb') as control:
            while True:
                extents=(Extent*8192)();request=Install(0,len(extents),C.addressof(extents),cursor,0)
                fcntl.ioctl(control,0xc0204934,request,True)
                rows.extend(dict(offset=e.offset,length=e.length,owner_references=e.binding,permanent=bool(e.generation)) for e in extents[:request.count])
                cursor=request.installed
                if request.count<len(extents):break
        return dict(ranges=rows,memmap=memmap())
    if op=='state':
        fd=os.open(root,os.O_RDONLY)
        try:
            values=(C.c_uint64*8)()
            with open('/dev/idax-control','rb') as control:
                request=Request(fd,8,C.addressof(values),0,0);fcntl.ioctl(control,0xc0204933,request,True)
            return dict(zip(('catalog_bytes','catalog_xarray_bytes','catalog_bindings','activations','activated_pages','dirty_events','source_object_bytes','entry_object_bytes'),values))
        finally:os.close(fd)
    if op in ('policy-cache','policy-reset'):
        parameters=Path('/sys/module/native_cache/parameters')
        epoch=parameters/'source_policy_epoch'
        if not epoch.exists():return dict(supported=False)
        if op=='policy-cache':(parameters/'cache_source_policy').write_text('Y' if req['enabled'] else 'N')
        value=(int(epoch.read_text())+1)&((1<<64)-1);epoch.write_text(str(value))
        return dict(supported=True,epoch=value)
    if op=='access-trace':
        tracing=Path('/sys/kernel/debug/tracing');instance=tracing/'instances/idax-access'
        if req['enabled']:
            instance.mkdir()
            (instance/'buffer_size_kb').write_text('8192')
            (instance/'events/idax_native/idax_native_access/enable').write_text('1')
            (instance/'tracing_on').write_text('1')
            return dict(enabled=True)
        (instance/'tracing_on').write_text('0')
        stats={p.parent.name:p.read_text() for p in (instance/'per_cpu').glob('cpu*/stats')}
        value=(instance/'trace').read_text()
        (instance/'events/idax_native/idax_native_access/enable').write_text('0')
        instance.rmdir()
        return dict(trace=value,cpu_stats=stats)
    if op=='trace':
        tracing=Path('/sys/kernel/debug/tracing');instance=tracing/'instances/idax-demand'
        if req['enabled']:
            instance.mkdir()
            available={line.split()[0] for line in (tracing/'available_filter_functions').read_text().splitlines()}
            roots=('idax_catalog_activate','idax_cache_read','idax_cache_fault','idax_cache_cow',
                'ext4_file_read_iter','do_munmap','exit_mmap','mprotect_fixup','do_anonymous_page','wp_page_copy',
                'handle_mm_fault','do_user_addr_fault','__alloc_pages','__folio_alloc','filemap_fault','page_reporting_process')
            functions=sorted(n for n in available if any(n==base or n.startswith(base+'.') for base in roots))
            (instance/'buffer_size_kb').write_text('8192')
            (instance/'set_ftrace_filter').write_text('\n'.join(functions))
            (instance/'current_tracer').write_text('function_graph')
            (instance/'options/funcgraph-tail').write_text('1')
            (instance/'tracing_on').write_text('1')
            return dict(functions=functions)
        (instance/'tracing_on').write_text('0')
        value=(instance/'trace').read_text();instance.rmdir()
        return dict(trace=value)
    if op=='parallel-first':
        import mmap
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from native_e2_guest import memmap
        path=root/req['file'];barrier=threading.Barrier(4)
        before=memmap() if req.get('native') else None
        libc=C.CDLL(None)
        libc.memcmp.argtypes=[C.c_void_p,C.c_void_p,C.c_size_t]
        libc.memcmp.restype=C.c_int
        expected=C.create_string_buffer(b'Q'*4096)
        def reader(n):
            with path.open('rb') as stream,mmap.mmap(stream.fileno(),0,access=mmap.ACCESS_COPY) as view:
                buffer=(C.c_char*len(view)).from_buffer(view)
                try:
                    barrier.wait(timeout=30)
                    # CDLL releases the GIL during the first memory accesses.
                    assert libc.memcmp(C.addressof(buffer)+n*4096,expected,4096)==0,n
                    return 4096
                finally:del buffer
        started=time.perf_counter_ns()
        with ThreadPoolExecutor(max_workers=4) as pool:verified=list(pool.map(reader,range(4)))
        return dict(workers=4,verified_bytes=sum(verified),byte_equal=True,
            elapsed_ns=time.perf_counter_ns()-started,before=before,after=memmap() if req.get('native') else None)
    if op=='reclaim':
        from native_e2_guest import status
        path=root/'small'
        before=path.read_bytes()
        import mmap
        with path.open('rb') as stream:
            with mmap.mmap(stream.fileno(),0,access=mmap.ACCESS_COPY) as view:
                for page in [15,0,8,31,16,24,3,2,1]:
                    assert view[page*4096:(page+1)*4096]==before[page*4096:(page+1)*4096]
                view[0:4096]=b'P'*4096
                assert view[:4096]==b'P'*4096 and path.read_bytes()==before
                assert view[4096:]==before[4096:]
        Path('/proc/sys/vm/drop_caches').write_text('3')
        assert path.read_bytes()==before
        state=status(path) if req['native'] else None
        if state:assert state['shared_pages']==len(before)//4096 and state['private_pages']==0,state
        return dict(bytes=len(before),cache=state,byte_equal=True,private_alias=True,backward_faults=True)
    if op=='branch-marker':
        (root/'branch-marker').write_bytes(b'Q'*(32<<10))
        return dict(bytes=32<<10)
    if op=='transition':
        from native_e2_guest import status
        ordinary=root/'ordinary';trained=root/'trained-small';replacement=root/'replacement'
        phase=req['phase']
        if phase=='grow':
            with ordinary.open('r+b') as stream:
                stream.seek(16<<10);stream.write(b'Q'*((1<<20)-(16<<10)));stream.flush();os.fsync(stream.fileno())
            replacement.unlink();replacement.write_bytes(b'Z'*(32<<10))
        elif phase=='shrink':
            with ordinary.open('r+b') as stream:stream.truncate(16<<10);os.fsync(stream.fileno())
        else:
            Path('/proc/sys/vm/drop_caches').write_text('3')
            size=req.get('ordinary_bytes',16<<10)
            assert ordinary.read_bytes()==b'Q'*size
            assert trained.read_bytes()==b'Q'*(16<<10)
            expected=b'Q'*(1<<20) if phase=='base' else b'Z'*(32<<10)
            assert replacement.read_bytes()==expected
        return dict(ordinary=dict(identity(ordinary),cache=status(ordinary)),
            trained=dict(identity(trained),cache=status(trained)),replacement=identity(replacement),byte_equal=True)
    if op=='exercise':
        import mmap
        path=root/'small'
        phase=req['phase']
        with path.open('r+b') as f:
            if phase==1:
                os.pwrite(f.fileno(),b'Z'*4096,4096)
                os.fsync(f.fileno())
            else:
                view=mmap.mmap(f.fileno(),0)
                view[8192:12288]=b'Y'*4096
                view.flush();view.close();os.fsync(f.fileno())
        Path('/proc/sys/vm/drop_caches').write_text('3')
        with path.open('rb') as f:
            assert os.pread(f.fileno(),4096,4096)==b'Z'*4096
            if phase==2:assert os.pread(f.fileno(),4096,8192)==b'Y'*4096
        new=root/'new-small'
        if phase==1:
            new.write_bytes(b'W'*25000)
            (root/'deleted-file').write_bytes(b'D'*8192)
        else:
            with new.open('r+b') as f:f.truncate(12288)
            assert new.read_bytes()==b'W'*12288
            (root/'deleted-file').unlink()
        return dict(writeback_reclaim=True,mmap_write=phase==2,small_file_bytes=new.stat().st_size)
    if op=='layouts':
        names=req.get('files')
        if names is None:
            names=[]
            for directory,_,files in os.walk(root):
                for name in files:
                    p=Path(directory)/name
                    if not p.is_symlink() and p.is_file() and p.stat().st_size>=4096:names.append(str(p.relative_to(root)))
        rows=[];seen=set();heat={}
        for name,ranges in req.get('heat',{}).items():
            try:heat.setdefault((root/name).stat().st_ino,[]).extend(ranges)
            except FileNotFoundError:continue
        for name in names:
            p=root/name
            ino=p.stat().st_ino
            if ino in seen:continue
            seen.add(ino)
            value=layout(p);rows.append(dict(identity(p),file=name,extents=value['extents'],heat=heat.get(ino,[])))
        return dict(files=rows,elapsed_ns=time.perf_counter_ns()-started)
    if op=='cache-resident':
        # mincore queries residency without touching file body. Full immutable
        # pages alone qualify; changed files and tails remain ordinary memory.
        import mmap
        result=[];private=0
        libc=C.CDLL(None,use_errno=True)
        for row in req['files']:
            path=root/row['file']
            try:
                st=path.stat()
                if not st.st_size:continue
                with path.open('rb') as stream, mmap.mmap(stream.fileno(),0,access=mmap.ACCESS_COPY) as view:
                    buf=(C.c_char*st.st_size).from_buffer(view)
                    try:
                        vec=(C.c_ubyte*((st.st_size+4095)//4096))()
                        if libc.mincore(C.c_void_p(C.addressof(buf)),C.c_size_t(st.st_size),vec):
                            raise OSError(C.get_errno(),'mincore')
                        valid=(st.st_ino==row['ino'] and st.st_size==row['size'] and
                            st.st_mtime_ns==row['mtime_ns'] and st.st_ctime_ns==row['ctime_ns'])
                        ranges=[]
                        for index,value in enumerate(vec):
                            if not value&1:continue
                            if not valid or (index+1)*4096>st.st_size:private+=4096;continue
                            if ranges and ranges[-1]['logical']+ranges[-1]['length']==index*4096:ranges[-1]['length']+=4096
                            else:ranges.append(dict(logical=index*4096,length=4096))
                        if ranges:result.append(dict(ino=row['ino'],generation=row['generation'],file=row['file'],ranges=ranges))
                    finally:del buf
            except FileNotFoundError:continue
        return dict(files=result,excluded_changed_or_tail_bytes=private,elapsed_ns=time.perf_counter_ns()-started,body_read_bytes=0)
    if op=='load':
        from catalog_wire import decode_batch
        storage,buffer,data,extents=decode_batch(req['payload'])
        built=time.perf_counter_ns()
        fd=os.open(root,os.O_RDONLY)
        try:
            with open('/dev/idax-control','rb') as control:
                request=Request(fd,len(data),C.addressof(data),0,0)
                fcntl.ioctl(control,0xc0204931,request,True)
        finally:os.close(fd)
        done=time.perf_counter_ns()
        return dict(files=len(data),extents=extents,elapsed_ns=done-started,build_ns=built-started,
                    ioctl_ns=done-built,ioctls=1,payload_bytes=len(storage))
    if op=='publish':
        profiling=req.get('startup_profile',False)
        build_ns=ioctl_ns=ioctls=0
        fd=os.open(root,os.O_RDONLY)
        try:
            with open('/dev/idax-control','rb') as control:
                for start in range(0,max(1,len(req['files'])),4096):
                    if profiling:begin=time.perf_counter_ns()
                    rows=req['files'][start:start+4096];arrays=[];data=(Record*len(rows))()
                    for n,row in enumerate(rows):
                        ext=(Extent*len(row['extents']))(*[Extent(**e) for e in row['extents']]);arrays.append(ext)
                        data[n]=Record(row['ino'],row['generation'],row['size'],C.addressof(ext),len(ext))
                    r=Request(fd,len(data),C.addressof(data),0,0)
                    if profiling:
                        build_ns+=time.perf_counter_ns()-begin;begin=time.perf_counter_ns()
                    fcntl.ioctl(control,0xc0204931,r,True)
                    if profiling:ioctl_ns+=time.perf_counter_ns()-begin;ioctls+=1
        finally:os.close(fd)
        result=dict(files=len(req['files']),elapsed_ns=time.perf_counter_ns()-started)
        if profiling:result.update(build_ns=build_ns,ioctl_ns=ioctl_ns,ioctls=ioctls)
        return result
    if op=='changes':
        return collect_changes(root,*ELIGIBILITY)
    if op=='accessed':return dict(files=changes(root,True))
    if op=='resident':
        if len(req['files'])>256 or sum(len(row['extents']) for row in req['files'])>4096:
            raise ValueError('resident batch bound')
        result=[];query_ns=intersection_ns=0
        for row in req['files']:intersect_extents(row['extents'],[],row['size'])
        with Batch(root) as batch:
            for row in req['files']:
                try:fd=batch.open(row)
                except OSError as e:
                    if e.errno==116:continue
                    raise
                try:
                    begin=time.perf_counter_ns();resident=batch.ranges(fd,1);query_ns+=time.perf_counter_ns()-begin
                    begin=time.perf_counter_ns();extents=intersect_extents(row['extents'],resident,row['size']);intersection_ns+=time.perf_counter_ns()-begin
                    if extents:result.append(dict(row,extents=extents))
                finally:os.close(fd)
        return dict(files=result,elapsed_ns=time.perf_counter_ns()-started,query_ns=query_ns,intersection_ns=intersection_ns,
            range_ioctls=getattr(batch,'range_calls',0),range_requested_bytes=getattr(batch,'range_requested_bytes',0))
    if op in ('handoff','hot'):
        if len(req['files'])>8192:raise ValueError('identity batch bound')
        if op=='handoff':
            if sum(len(row['extents']) for row in req['files'])>4096:raise ValueError('handoff batch bound')
            for row in req['files']:intersect_extents(row['extents'],[],row['size'])
        result=[]
        with Batch(root) as batch:
            for row in req['files']:
                try:fd=batch.open(row)
                except OSError as e:
                    if e.errno==116:continue
                    raise
                try:
                    if op=='handoff' and row['extents']:result.append(batch.install(fd,row['extents']))
                    if op=='hot':result.extend(batch.ranges(fd,req.get('flags',2)))
                finally:os.close(fd)
        return dict(rows=result,elapsed_ns=time.perf_counter_ns()-started,
            range_ioctls=getattr(batch,'range_calls',0),range_requested_bytes=getattr(batch,'range_requested_bytes',0))
    raise ValueError(op)
