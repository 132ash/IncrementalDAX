"""Fixed eight-tool write trajectory; verification compares all file bytes."""
import ctypes
import mmap
import os
import time


def command(root, request, native):
    if request.get('bench')=='lightweight':
        import lightweight_guest
        return lightweight_guest.command(root,request,native)
    import native_mapping_guest as mapping
    if request.get('bench')=='writes':return write_bench(root,request,native)
    if request.get('bench')=='lifecycle':return lifecycle(root,request)
    step=request['step'];started=time.perf_counter_ns()
    directory=root/'checkpoint-writes'
    def call(op,**kw):return mapping.command(root,dict(operation='mapping-'+op,**kw),native)
    if step==0:
        directory.mkdir()
        call('open',file='shared',aliases=2)
        return dict(prepared=True)
    if step==1:
        call('scan',file='shared')
        assert (root/'trained-small').read_bytes()==b'Q'*(16<<10)
    elif step==2:
        for n in range(168):(directory/f'small-{n}').write_bytes(bytes([65+n%26])*(16<<10))
    elif step==3:
        (directory/'small-0').rename(directory/'renamed')
        os.link(directory/'small-1',directory/'hardlink')
        (directory/'small-2').unlink();(directory/'small-2').write_bytes(b'Z'*8192)
        (directory/'small-3').unlink()
    elif step==4:
        call('write',file='shared',bytes=(256 if request.get('large') else 4)<<20,byte=82,sync=True)
    elif step==5:
        row=mapping.FILES[str(root/'shared')]
        view=row['views'][0]
        # This VMA predates CP1. Consecutive stores use the same writable mapping.
        view[4<<20:8<<20]=b'S'*(4<<20)
        view[5<<20:6<<20]=b'T'*(1<<20)
        row['changes'].extend([(4<<20,4<<20,83),(5<<20,1<<20,84)])
        assert row['views'][1][5<<20:6<<20]==b'T'*(1<<20)
        view.flush();os.fsync(row['fd'])
        with mmap.mmap(row['fd'],4096,access=mmap.ACCESS_COPY) as private:
            private[:]=b'P'*4096
            assert private[:]==b'P'*4096 and os.pread(row['fd'],4096,0)==b'R'*4096
    elif step==6:
        with (root/'ordinary').open('r+b') as stream:
            stream.seek(16<<10);stream.write(b'Q'*((1<<20)-(16<<10)));stream.flush();os.fsync(stream.fileno())
        with (root/'replacement').open('r+b') as stream:stream.truncate(16<<10);os.fsync(stream.fileno())
    elif step==7:
        with (root/'trained-small').open('r+b') as stream:
            stream.write(b'U'*4096);stream.flush();os.fsync(stream.fileno())
        with (directory/'holes').open('w+b') as stream:
            stream.write(b'V'*4096);stream.seek((1<<20)+17);stream.write(b'W'*3000)
            stream.flush();os.fsync(stream.fileno())
            libc=ctypes.CDLL(None,use_errno=True)
            if libc.fallocate(stream.fileno(),3,ctypes.c_longlong(4096),ctypes.c_longlong(65536)):
                raise OSError(ctypes.get_errno(),'punch hole')
    elif step==8:
        call('write',file='shared',offset=12<<20,bytes=4<<20,byte=88,sync=True)
        call('verify',file='shared')
        verify(root,8)
    else:raise ValueError(step)
    return dict(step=step,elapsed_ns=time.perf_counter_ns()-started,large=bool(request.get('large')))


def write_bench(root,request,native):
    from native_e2_guest import status
    path=root/request['file'];size=path.stat().st_size
    fd=os.open(path,os.O_RDWR);view=None
    try:
        view=mmap.mmap(fd,size,flags=mmap.MAP_SHARED,prot=mmap.PROT_READ|mmap.PROT_WRITE)
        started=time.perf_counter_ns()
        assert view[:]==bytes([request['expected']])*size
        read_ns=time.perf_counter_ns()-started
        before=status(path) if native else None
        iterations=[]
        for byte in request['values']:
            block=bytes([byte])*4096;syncs=[];write_ns=0;started=time.perf_counter_ns()
            for offset in range(0,size,4096):
                begin=time.perf_counter_ns()
                if request['mode']=='pwrite':assert os.pwrite(fd,block,offset)==4096
                else:view[offset:offset+4096]=block
                write_ns+=time.perf_counter_ns()-begin
                period=min(size,256<<10) if request['sync']=='periodic' else size
                if (offset+4096)%period==0:
                    begin=time.perf_counter_ns();os.fsync(fd);syncs.append(time.perf_counter_ns()-begin)
            elapsed=time.perf_counter_ns()-started
            assert view[:]==bytes([byte])*size
            assert os.pread(fd,size,0)==bytes([byte])*size
            iterations.append(dict(byte=byte,write_ns=write_ns,sync_ns=sum(syncs),sync_samples_ns=syncs,
                elapsed_ns=elapsed,bytes=size,byte_equal=True))
        return dict(file=request['file'],mode=request['mode'],sync=request['sync'],size=size,
            read_ns=read_ns,cache_before=before,iterations=iterations)
    finally:
        if view is not None:view.close()
        os.close(fd)


def lifecycle(root,request):
    generation=request['generation']
    size=(1<<20) if generation%2 else (16<<10)
    replacement_size=(32<<10) if generation%2 else (1<<20)
    expected={'ordinary':b'Q'*size,'trained-small':bytes([112+generation])*4096+b'Q'*(12<<10),
              'replacement':bytes([80+generation])*replacement_size}
    if request.get('write'):
        (root/'replacement').unlink()
        for name,data in expected.items():
            with (root/name).open('wb') as stream:
                stream.write(data);stream.flush();os.fsync(stream.fileno())
    for name,data in expected.items():assert (root/name).read_bytes()==data,(generation,name)
    return dict(generation=generation,byte_equal=True,
        files=[dict(file=name,ino=(root/name).stat().st_ino,size=len(data)) for name,data in expected.items()])


def verify(root, step):
    directory=root/'checkpoint-writes';verified=0
    if step>=2:
        for n in range(168):
            name='renamed' if n==0 and step>=3 else f'small-{n}'
            if n==3 and step>=3:
                assert not (directory/name).exists();continue
            expected=b'Z'*8192 if n==2 and step>=3 else bytes([65+n%26])*(16<<10)
            assert (directory/name).read_bytes()==expected,name
            verified+=len(expected)
        if step>=3:assert (directory/'hardlink').stat().st_ino==(directory/'small-1').stat().st_ino
    for name,size in [('ordinary',(1<<20) if step>=6 else (16<<10)),('replacement',(16<<10) if step>=6 else (1<<20)),('trained-small',16<<10)]:
        expected=b'Q'*size
        if name=='trained-small' and step>=7:expected=b'U'*4096+expected[4096:]
        assert (root/name).read_bytes()==expected,name
        verified+=size
    if step>=7:
        expected=b'V'*4096+b'\0'*((1<<20)+17-4096)+b'W'*3000
        assert (directory/'holes').read_bytes()==expected
        verified+=len(expected)
    return dict(byte_equal=True,verified_bytes=verified,step=step)
