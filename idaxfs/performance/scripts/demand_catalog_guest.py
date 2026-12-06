"""Guest manifest and incremental-layout commands. Inode handles avoid tree walks."""
import ctypes as C
import fcntl
import json
import os
from pathlib import Path
import struct
import time
from array import array
from native_e2_guest import Extent, Install, layout, install, dump_ranges


def query_module():
    import catalog_query
    return catalog_query

class Request(C.Structure):
    _fields_=[('fd',C.c_int),('count',C.c_uint),('rows',C.c_uint64),('cursor',C.c_uint64),('flags',C.c_uint64)]
class Record(C.Structure):
    _fields_=[(k,C.c_uint64) for k in ('ino','generation','size','extents','count')]
class Change(C.Structure):
    _fields_=[(k,C.c_uint64) for k in ('ino','generation','first','last')]
class Ranges(C.Structure):
    _fields_=[('fd',C.c_int),('count',C.c_uint)]+[(k,C.c_uint64) for k in
        ('rows','ino','page','mode','epoch','visited')]
class Range(C.Structure):
    _fields_=[(k,C.c_uint64) for k in ('ino','generation','size')]+[('extent',Extent)]
class BlockRequest(C.Structure):
    _fields_=[('fd',C.c_int),('operation',C.c_uint)]+[(k,C.c_uint64) for k in
        ('generation','image_bytes','entry','level','minimum','rows','count','mutable_count','flags')]
class BlockSource(C.Structure):
    _fields_=[(k,C.c_uint64) for k in ('kind','slot','offset','length','binding','generation')]
class BlockMutable(C.Structure):
    _fields_=[('logical',C.c_uint64),('length',C.c_uint64)]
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

    def changes(self,accessed=False,packed=False,full_scan=False):
        rows=bytearray() if packed else [];cursor=0
        data=(Change*4096)()
        while True:
            req=Request(self.rootfd,len(data),C.addressof(data),cursor,int(accessed)|(2 if full_scan else 0))
            fcntl.ioctl(self.control,0xc0204932,req,True)
            if packed:
                rows.extend(C.string_at(C.addressof(data),req.count*C.sizeof(Change)))
                if len(rows)>query_module().MAX_DATA:raise OverflowError('active query response bound')
            else:rows.extend({k:getattr(r,k) for k,_ in Change._fields_} for r in data[:req.count])
            if req.count<len(data):break
            if req.cursor<=cursor:raise RuntimeError('catalog cursor did not advance')
            cursor=req.cursor
        return rows

    def ranges(self,fd,flags,packed=False,limit=None):
        rows=bytearray() if packed else [];cursor=0;capacity=64
        if limit==0:return rows
        while True:
            if not hasattr(self,'range_buffer') or len(self.range_buffer)<capacity:
                self.range_buffer=(Extent*capacity)()
            values=self.range_buffer
            request=Install(fd,capacity,C.addressof(values),cursor,flags)
            fcntl.ioctl(self.control,0xc020492e,request,True)
            self.range_calls=getattr(self,'range_calls',0)+1
            self.range_requested_bytes=getattr(self,'range_requested_bytes',0)+capacity*C.sizeof(Extent)
            if packed:
                count=request.count;finished=False
                if limit is not None:
                    while count and values[count-1].logical>=limit:count-=1;finished=True
                    if count and values[count-1].logical+values[count-1].length>=limit:
                        values[count-1].length=limit-values[count-1].logical;finished=True
                rows.extend(C.string_at(C.addressof(values),count*C.sizeof(Extent)))
                if len(rows)>query_module().MAX_DATA:raise OverflowError('range query response bound')
                if finished:break
            else:rows.extend({k:getattr(e,k) for k,_ in Extent._fields_} for e in values[:request.count])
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
    if op=='k3':
        from lightweight_k3_guest import command as k3
        return k3(root,req)
    if op=='block-dirty':
        with Batch(root) as batch:
            data=(Change*1)()
            request=Request(batch.rootfd,1,C.addressof(data),0,0)
            fcntl.ioctl(batch.control,0xc0204932,request,True)
        return dict(dirty=bool(request.count),elapsed_ns=time.perf_counter_ns()-started)
    if op=='block-root':
        action=req['action']
        operations={'begin':0,'sources':1,'mutable':2,'commit':3,'stats':4,'abort':5}
        with Batch(root) as batch:
            request=BlockRequest(fd=batch.rootfd,operation=operations[action])
            if action=='begin':
                for key in ('generation','image_bytes','entry','level'):setattr(request,key,req['root'][key])
                request.minimum=req['minimum'];request.mutable_count=req['mutable_count']
            elif action in ('sources','mutable'):
                kind=BlockSource if action=='sources' else BlockMutable
                limit=512 if action=='sources' else 2048
                if len(req['rows'])>limit:raise ValueError('block transfer bound')
                data=(kind*len(req['rows']))(*(kind(**r) for r in req['rows']))
                request.rows=C.addressof(data);request.count=len(data)
            elif action=='commit':request.count=req['resources']
            elif action=='stats':
                data=(C.c_uint64*8)();request.rows=C.addressof(data);request.count=len(data)
            fcntl.ioctl(batch.control,0xc0504939,request,True)
        if action=='stats':return dict(zip(('lookups','visited_nodes','resolved_windows','root_switches',
            'pruned_records','generation','private_root_bytes','resources'),data))
        return dict(action=action,elapsed_ns=time.perf_counter_ns()-started)
    if op=='ranges':
        mode=req['mode']
        if mode not in (1,2):raise ValueError('catalog range mode')
        values=(Range*4096)()
        with Batch(root) as batch:
            request=Ranges(batch.rootfd,len(values),C.addressof(values),req.get('ino',0),
                req.get('page',0),mode,req.get('epoch',0),0)
            tick=time.perf_counter_ns()
            fcntl.ioctl(batch.control,0xc0384935,request,True)
            ioctl_ns=time.perf_counter_ns()-tick
        data=C.string_at(C.addressof(values),request.count*C.sizeof(Range))
        metadata=json.dumps(dict(ino=request.ino,page=request.page,
            epoch=request.epoch,visited=request.visited,range_ioctls=1,handle_opens=0,
            ranges=request.count,ioctl_ns=ioctl_ns,elapsed_ns=time.perf_counter_ns()-started),separators=(',',':')).encode()
        return struct.pack('<8sII',b'IDAXQRY1',len(metadata),len(data))+metadata+data
    if op=='range-handoff':
        profiling=req.get('checkpoint_diagnostic',False)
        if profiling:
            from native_checkpoint_guest import handoff_profile
            from native_e2_guest import memmap
            before=handoff_profile()
            registration=memmap()
        rows=req['files'];arrays=[];data=(Record*len(rows))()
        if not 0<len(rows)<=256 or sum(len(r['extents']) for r in rows)>4096:
            raise ValueError('range handoff batch bound')
        for n,row in enumerate(rows):
            ext=(Extent*len(row['extents']))(*(Extent(**e) for e in row['extents']))
            arrays.append(ext)
            data[n]=Record(row['ino'],row['generation'],row['size'],C.addressof(ext),len(ext))
        with Batch(root) as batch:
            request=Request(batch.rootfd,len(rows),C.addressof(data),0,req['epoch'])
            tick=time.perf_counter_ns()
            fcntl.ioctl(batch.control,0xc0204936,request,True)
            ioctl_ns=time.perf_counter_ns()-tick
        return dict(rows=[dict(installed=request.cursor)],range_ioctls=1,handle_opens=0,
            ioctl_ns=ioctl_ns,
            kernel_profile={k:v-before[k] for k,v in handoff_profile().items()} if profiling else {},
            registration={k:v-registration[k] for k,v in memmap().items()
                if k in ('registrations','registration_ns')} if profiling else {},
            elapsed_ns=time.perf_counter_ns()-started)
    if op=='publish' and 'eligibility' in req:
        command(root,dict(operation='catalog-eligibility',**req['eligibility']))
    if op in ('accessed-packed','query'):
        catalog_query=query_module()
        if catalog_query.NATIVE is None:catalog_query.initialize_native()
        data=bytearray();query_ns=0;queried=0
        try:
            with Batch(root) as batch:
                if op=='accessed-packed':data=batch.changes(accessed=True,packed=True)
                elif catalog_query.NATIVE is not None:
                    data,metrics=catalog_query.native_query(batch.rootfd,batch.control,req['payload'])
                    return catalog_query.reply(data,dict(metrics,elapsed_ns=time.perf_counter_ns()-started,
                        payload_bytes=len(data),native=True))
                else:
                    flags,identities=catalog_query.decode_identities(req['payload'])
                    for row in identities:
                        try:fd=batch.open(row)
                        except OSError as error:
                            if error.errno==116:continue
                            raise
                        try:
                            tick=time.perf_counter_ns();ranges=batch.ranges(fd,flags,packed=True,
                                limit=row['size']//4096*4096 if flags==1 else None)
                            query_ns+=time.perf_counter_ns()-tick;queried+=1
                            if not ranges:continue
                            if flags==1:data.extend(catalog_query.FILE.pack(row['ino'],row['generation'],row['size'],len(ranges)//catalog_query.EXTENT.size))
                            data.extend(ranges)
                            if len(data)>catalog_query.MAX_DATA:raise OverflowError('query response bound')
                        finally:os.close(fd)
            return catalog_query.reply(data,dict(elapsed_ns=time.perf_counter_ns()-started,
                query_ns=query_ns,queried_files=queried,payload_bytes=len(data),
                range_ioctls=getattr(batch,'range_calls',0),range_requested_bytes=getattr(batch,'range_requested_bytes',0)))
        except OverflowError:
            return dict(fallback=True,elapsed_ns=time.perf_counter_ns()-started)
    if op=='eligibility':
        global ELIGIBILITY
        minimum=req['minimum'];trained=req['trained']
        if type(minimum) is not int or not 0<=minimum<1<<63 or len(trained)>8192:
            raise ValueError('catalog eligibility bounds')
        if any(type(k) is not int or not 0<=k<1<<64 for k in trained) or any(a>=b for a,b in zip(trained,trained[1:])):
            raise ValueError('catalog eligibility ordering')
        ELIGIBILITY=(minimum,array('Q',trained))
        return dict(trained=len(trained),bytes=len(trained)*8)
    if op=='lightweight-stats':
        values=(C.c_uint64*16)()
        tail=(C.c_uint64*8)()
        with open('/dev/idax-control','rb') as control:
            fcntl.ioctl(control,0x80804937,values,True)
            fcntl.ioctl(control,0x80404938,tail,True)
        result=dict(zip(('window_maps','window_unmaps','window_bytes','window_reserved','window_fallbacks',
            'short_calls','short_bytes','short_hits','short_maps','short_unmaps','short_windows','short_virtual_bytes',
            'compact_enabled','short_enabled','short_prepare_calls','short_prepare_bytes'),values))
        result['tail']=dict(zip(('attempts','filled','bytes','stale','existing','fallback','small_files_only','enabled'),tail))
        parameter=Path('/sys/module/native_cache/parameters/tail_read_only')
        result['tail']['read_only']=parameter.exists() and parameter.read_text().strip()=='Y'
        parameter=Path('/sys/module/native_cache/parameters/tail_exec_fallback')
        result['tail']['exec_fallback']=parameter.exists() and parameter.read_text().strip()=='Y'
        parameter=Path('/sys/module/native_cache/parameters/exec_bounded_hints')
        result['exec_bounded_hints']=parameter.exists() and parameter.read_text().strip()=='Y'
        return result
    if op=='registration':
        from native_e2_guest import Install,memmap
        rows=[];cursor=0;ioctl_ns=materialize_ns=calls=0
        with open('/dev/idax-control','rb') as control:
            extents=(Extent*8192)()
            while True:
                request=Install(0,len(extents),C.addressof(extents),cursor,0)
                tick=time.perf_counter_ns()
                fcntl.ioctl(control,0xc0204934,request,True)
                ioctl_ns+=time.perf_counter_ns()-tick;calls+=1;tick=time.perf_counter_ns()
                rows.extend(dict(offset=e.offset,length=e.length,owner_references=e.binding,permanent=bool(e.generation)) for e in extents[:request.count])
                materialize_ns+=time.perf_counter_ns()-tick
                cursor=request.installed
                if request.count<len(extents):break
        state=memmap()
        return dict(ranges=rows,memmap=state,query=dict(ioctl_ns=ioctl_ns,
            materialize_ns=materialize_ns,ioctls=calls,ranges=len(rows),elapsed_ns=time.perf_counter_ns()-started))
    if op=='state':
        fd=os.open(root,os.O_RDONLY)
        try:
            values=(C.c_uint64*12)()
            with open('/dev/idax-control','rb') as control:
                request=Request(fd,len(values),C.addressof(values),0,0);fcntl.ioctl(control,0xc0204933,request,True)
            result=dict(zip(('catalog_bytes','catalog_xarray_bytes','catalog_bindings','activations','activated_pages','dirty_events','source_object_bytes','entry_object_bytes',
                'resident_members','live_members','range_transitions','range_batches'),values))
            try:result['block_index']=command(root,dict(operation='catalog-block-root',action='stats'))
            except OSError as error:
                if error.errno not in (22,25):raise
            return result
        finally:os.close(fd)
    if op in ('policy-cache','policy-reset'):
        parameters=Path('/sys/module/native_cache/parameters')
        epoch=parameters/'source_policy_epoch'
        if not epoch.exists():return dict(supported=False)
        if op=='policy-cache':(parameters/'cache_source_policy').write_text('Y' if req['enabled'] else 'N')
        value=(int(epoch.read_text())+1)&((1<<64)-1);epoch.write_text(str(value))
        return dict(supported=True,epoch=value)
    if op=='branch-marker':
        (root/'branch-marker').write_bytes(b'Q'*(32<<10))
        return dict(bytes=32<<10)
    if op=='load':
        from catalog_wire import decode_batch
        storage,buffer,data,extents=decode_batch(req['payload'])
        if len(data)>=256:query_module()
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
        result=dict(files=len(req['files']),elapsed_ns=time.perf_counter_ns()-started,range_catalog=True)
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
        def handoff_counters():
            with open('/dev/idax-control','rb') as control:
                data=bytearray(64);fcntl.ioctl(control,0x8040492c,data,True)
            return dict(zip(('scanned','kept_shared','pinned','register_ns','unmap_ns',
                'invalidate_ns','insert_ns','total_ns'),struct.unpack('=8Q',data)))
        diagnostic=op=='handoff' and req.get('checkpoint_diagnostic')
        before=handoff_counters() if diagnostic else None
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
        value=dict(rows=result,elapsed_ns=time.perf_counter_ns()-started,
            range_ioctls=getattr(batch,'range_calls',0),range_requested_bytes=getattr(batch,'range_requested_bytes',0))
        if diagnostic:value['kernel_profile']={k:v-before[k] for k,v in handoff_counters().items()}
        return value
    from demand_catalog_checks_guest import command as check_command
    return check_command(root,req)
