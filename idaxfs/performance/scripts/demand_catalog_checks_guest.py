"""Guest lifecycle exercises and detailed observations, loaded on demand."""
import ctypes as C
import fcntl
import os
from pathlib import Path
import struct
import time
from demand_catalog_guest import Batch, identity
from native_e2_guest import layout


def command(root, req):
    op=req['operation'].removeprefix('catalog-');started=time.perf_counter_ns()
    if op=='index-audit':
        parameter=Path('/sys/module/native_cache/parameters/profile')
        previous=parameter.read_text();parameter.write_text('Y')
        try:
            result={}
            with Batch(root) as batch:
                for accessed,name in ((False,'dirty'),(True,'accessed')):
                    indexed=batch.changes(accessed=accessed)
                    scanned=batch.changes(accessed=accessed,full_scan=True)
                    if indexed!=scanned:raise ValueError('catalog '+name+' index differs from full traversal')
                    result[name]=len(indexed)
            return dict(result,equal=True)
        finally:parameter.write_text(previous)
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
    if op=='exec-window':
        import mmap
        parameter=Path('/sys/module/native_cache/parameters/exec_bounded_hints')
        assert parameter.read_text().strip()=='Y'
        path=root/'large-tail-source'
        with path.open('rb') as stream,mmap.mmap(stream.fileno(),0,
                flags=mmap.MAP_PRIVATE,prot=mmap.PROT_READ|mmap.PROT_EXEC) as view:
            for page in (0,32,64):assert view[page*4096:page*4096+32]==b'Q'*32
        return dict(executable_mapping=True,jumps=[0,32,64],byte_equal=True)
    if op=='tail-scope':
        import mmap
        from native_e2_guest import status
        rows=[]
        def filled():
            result=bytearray(64)
            with open('/dev/idax-control','rb') as control:
                fcntl.ioctl(control,(2<<30)|(64<<16)|(ord('I')<<8)|56,result,True)
            return struct.unpack('=8Q',result)[1]
        for name,size,expected_fills in [('far-tail-source',(320<<10)+17,1),
                                         ('large-tail-source',(512<<10)+17,
                                          0 if req.get('small_files_only',True) else 1)]:
            if req.get('read_only'):expected_fills=0
            path=root/name
            os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
            before=filled()
            with path.open('rb') as stream,mmap.mmap(stream.fileno(),size,access=mmap.ACCESS_READ) as view:
                for page in (0,16,32,48):assert view[page*4096]==81
                assert filled()==before,'EOF filled beyond the current fault window'
                assert view[size-17:]==b'Q'*17
                assert filled()==before+expected_fills
                assert status(path)['private_pages']>=1
                assert view[:]==b'Q'*size
            rows.append(dict(file=name,bytes=size,tail_fills=expected_fills,byte_equal=True))
        read_tail=None
        if req.get('read_only'):
            path=root/'large-tail-source';size=path.stat().st_size
            os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
            before=filled()
            with path.open('rb',buffering=0) as stream:
                assert os.pread(stream.fileno(),17,size-17)==b'Q'*17
            assert filled()==before+1
            assert status(path)['private_pages']>=1
            read_tail=dict(bytes=17,tail_fills=1,byte_equal=True)
        return dict(files=rows,lookahead_did_not_fill_tail=True,read_tail=read_tail)
    if op=='tail-exec':
        import mmap
        from contextlib import ExitStack
        from native_e2_guest import status
        path=root/'far-tail-source';size=path.stat().st_size;rows=[]
        def filled():
            result=bytearray(64)
            with open('/dev/idax-control','rb') as control:
                fcntl.ioctl(control,0x80404938,result,True)
            return struct.unpack('=8Q',result)[1]
        for case,executable,aliases,expected in [('data',False,1,1),
                ('executable',True,2,0),('bounded-alias-scan',False,17,0),
                ('data-after-unmap',False,1,1)]:
            os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
            before=filled()
            with path.open('rb') as stream,ExitStack() as stack:
                views=[stack.enter_context(mmap.mmap(stream.fileno(),size,
                    flags=mmap.MAP_PRIVATE,prot=mmap.PROT_READ |
                    (mmap.PROT_EXEC if executable and n==0 else 0))) for n in range(aliases)]
                assert views[-1][size-17:]==b'Q'*17
                assert filled()==before+expected,(case,before,filled())
                assert status(path)['private_pages']>=1
                assert views[0][0:32]==b'Q'*32
            rows.append(dict(case=case,aliases=aliases,tail_fills=expected,byte_equal=True))
        return dict(rows=rows,scan_limit=16,no_retained_mode=True)
    if op=='short-hint':
        from native_e2_guest import status
        path=root/'short-replay';size=(64<<10)+17
        fd=os.open(path,os.O_RDONLY)
        try:assert os.pread(fd,size+1,0)==b'V'*size
        finally:os.close(fd)
        state=status(path)
        assert not state['private_pages'] and not state['shared_pages'],state
        return dict(bytes=size,cache=state,byte_equal=True)
    if op=='short-eof':
        from native_e2_guest import status
        path=root/'tail-source';size=path.stat().st_size
        os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
        rows=[]
        for repeated in range(2):
            fd=os.open(path,os.O_RDONLY)
            try:
                assert os.pread(fd,0,0)==b''
                parts=[]
                while part:=os.read(fd,4096):parts.append(part)
                assert b''.join(parts)==b'Q'*size
                assert os.read(fd,4096)==b''
                assert os.pread(fd,0,size-1)==b''
                assert os.pread(fd,1,size+4096)==b''
            finally:os.close(fd)
            state=status(path)
            assert state['private_pages']==state['shared_pages']==0,state
            rows.append(state)
        return dict(bytes=size,reopens=len(rows),empty_reads=True,cache=rows,byte_equal=True)
    if op=='absent-source':
        from native_e2_guest import status
        path=root/'absent-source';size=(512<<10)+1
        if req.get('action')=='grow':
            for _ in range(3):assert path.read_bytes()==b'Q'
            before=status(path)
            assert before['private_pages']==1 and not before['shared_pages'],before
            fd=os.open(path,os.O_RDWR)
            try:
                assert os.pwrite(fd,b'R'*size,0)==size
                os.fsync(fd)
            finally:os.close(fd)
        assert path.read_bytes()==b'R'*size
        state=status(path)
        if req.get('action')=='grow':
            assert state['private_pages']==129 and not state['shared_pages'],state
        else:
            assert state['shared_pages']==128 and state['private_pages']==1,state
        return dict(ino=path.stat().st_ino,bytes=size,cache=state,byte_equal=True)
    if op=='tail-check':
        from native_e2_guest import status
        libc=C.CDLL(None,use_errno=True)
        libc.mmap.argtypes=[C.c_void_p,C.c_size_t,C.c_int,C.c_int,C.c_int,C.c_longlong]
        libc.mmap.restype=C.c_void_p
        libc.munmap.argtypes=[C.c_void_p,C.c_size_t]
        version=req.get('version',0);action=req.get('action','verify');rows=[]
        for name,size in [('tail-source',8193),('tiny-source',511)]:
            path=root/name;last=81 if not version else 85+version
            expected=b'Q'*(size-1)+bytes([last])
            if action=='write':
                fd=os.open(path,os.O_RDWR)
                try:os.pwrite(fd,bytes([last]),size-1);os.fsync(fd)
                finally:os.close(fd)
            os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
            fd=os.open(path,os.O_RDWR)
            views=[]
            try:
                # Raw mmap permits inspection of the zero-filled EOF suffix.
                start=size//4096*4096;valid=size-start
                for flags in (1,1,2):
                    address=libc.mmap(None,4096,3,flags,fd,start)
                    if address in (None,C.c_void_p(-1).value):raise OSError(C.get_errno(),'tail mmap')
                    views.append(address)
                    assert C.string_at(address,4096)==expected[start:]+bytes(4096-valid)
                state=status(path)
                assert state['private_pages']>=1 and state['shared_pages']<=size//4096,state
                C.c_ubyte.from_address(views[2]+valid-1).value=99
                assert C.string_at(views[0],valid)==expected[start:]
                assert os.pread(fd,size+1,0)==expected
                if action=='exercise':
                    C.c_ubyte.from_address(views[0]+valid-1).value=77
                    assert C.c_ubyte.from_address(views[1]+valid-1).value==77
                    os.fsync(fd)
                    assert os.pread(fd,size+1,0)==expected[:-1]+b'M'
                rows.append(dict(file=name,cache=state,bytes=size,zero_suffix=4096-valid))
            finally:
                for address in views:assert libc.munmap(address,4096)==0
                os.close(fd)
            if action=='exercise':
                link=root/(name+'-link');os.link(path,link)
                assert link.read_bytes()==expected[:-1]+b'M'
                with path.open('r+b',buffering=0) as stream:
                    stream.truncate(123);stream.truncate(6000);os.fsync(stream.fileno())
                Path('/proc/sys/vm/drop_caches').write_text('3')
                assert link.read_bytes()==b'Q'*123+bytes(6000-123)
                path.unlink();path.write_bytes(b'Z'*511)
                assert path.read_bytes()==b'Z'*511
                assert link.read_bytes()==b'Q'*123+bytes(6000-123)
                link.unlink()
        return dict(files=rows,byte_equal=True,tail_ordinary=True,private_alias=True,
            lifecycle=action=='exercise')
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
                    if not p.is_symlink() and p.is_file() and p.stat().st_size>0:names.append(str(p.relative_to(root)))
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
    raise ValueError(op)
