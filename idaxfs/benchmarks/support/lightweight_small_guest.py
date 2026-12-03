"""Read and mmap the same complete 32 MiB small-file set."""
import mmap
import os
from pathlib import Path
import resource
import time
import ctypes as C

SIZES=[4096]*512+[16384]*384+[65536]*384
MAPPINGS=[]
_soft,_hard=resource.getrlimit(resource.RLIMIT_NOFILE)
if _soft<4096:resource.setrlimit(resource.RLIMIT_NOFILE,(4096,max(_hard,4096)))


def command(root,request):
    action=request['action'];directory=root/'lightweight-k2'
    before=resource.getrusage(resource.RUSAGE_SELF);started=time.perf_counter_ns()
    result={}
    if action in ('k2-close','k2-reset'):
        for mapping in MAPPINGS:mapping.close()
        MAPPINGS.clear()
        if action=='k2-reset':
            os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
    elif action=='k2-scan':
        kind=request['kind'];repeats=request.get('repeats',1)
        for repeat in range(repeats):
            for n,size in enumerate(SIZES):
                expected=bytes([65+n%26])*size
                if kind=='read':
                    with (directory/str(n)).open('rb',buffering=0) as stream:data=stream.read(size+1)
                elif kind=='mmap':
                    if n>=len(MAPPINGS):
                        with (directory/str(n)).open('rb') as stream:
                            MAPPINGS.append(mmap.mmap(stream.fileno(),size,access=mmap.ACCESS_READ))
                    data=MAPPINGS[n][:]
                else:raise ValueError(kind)
                if data!=expected:raise ValueError('small-file data differs: '+str(n))
        result=dict(files=len(SIZES),bytes=sum(SIZES)*repeats,byte_equal=True,kind=kind,repeats=repeats)
    elif action=='k2-lifecycle':
        libc=C.CDLL(None,use_errno=True)
        libc.pread.argtypes=[C.c_int,C.c_void_p,C.c_size_t,C.c_longlong]
        libc.pread.restype=C.c_ssize_t
        # A user-buffer write fault reenters this same source inode.
        fd=os.open(directory/'0',os.O_RDWR)
        with mmap.mmap(fd,4096,access=mmap.ACCESS_WRITE) as view:
            address=C.addressof(C.c_char.from_buffer(view))
            assert libc.pread(fd,address,4096,0)==4096
            assert view[:]==b'A'*4096
            os.fsync(fd)
        os.close(fd)
        # Warm immutable entries, then fault a private alias as the output
        # buffer of a repeat read. The read reference must survive that COW.
        fd=os.open(directory/'1',os.O_RDONLY)
        with mmap.mmap(fd,4096,access=mmap.ACCESS_READ) as source:
            assert source[:]==b'B'*4096
            assert os.pread(fd,4096,0)==b'B'*4096
            with mmap.mmap(fd,4096,access=mmap.ACCESS_COPY) as output:
                address=C.addressof(C.c_char.from_buffer(output))
                assert libc.pread(fd,address,4096,0)==4096
                assert output[:]==source[:]==b'B'*4096
                output[0]=90
                assert os.pread(fd,4096,0)==b'B'*4096
        os.close(fd)
        fd=os.open(directory/'512',os.O_RDONLY)
        with mmap.mmap(-1,16384) as view:
            address=C.addressof(C.c_char.from_buffer(view))
            assert libc.pread(fd,address,16358,13)==16358
            assert view[:16358]==bytes([65+512%26])*16358
        os.close(fd)
        # A pipe keeps an old source page pinned after its mapping leaves.
        # Reuse other slots, then release the pin before allocating another.
        class IOV(C.Structure):
            _fields_=[('base',C.c_void_p),('length',C.c_size_t)]
        libc.vmsplice.argtypes=[C.c_int,C.POINTER(IOV),C.c_ulong,C.c_uint]
        libc.vmsplice.restype=C.c_ssize_t
        fd=os.open(directory/'2',os.O_RDWR)
        view=mmap.mmap(fd,4096,access=mmap.ACCESS_WRITE)
        assert view[:]==b'C'*4096
        read_fd,write_fd=os.pipe()
        iov=IOV(C.addressof(C.c_char.from_buffer(view)),4096)
        assert libc.vmsplice(write_fd,C.byref(iov),1,0)==4096
        view.close();os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED);os.close(fd)
        for n in (3,4):
            fd=os.open(directory/str(n),os.O_RDONLY)
            os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
            time.sleep(.1)
            with mmap.mmap(fd,4096,access=mmap.ACCESS_READ) as other:
                assert other[:]==bytes([65+n])*4096
            os.close(fd)
            if n==3:
                assert os.read(read_fd,4096)==b'C'*4096
                os.close(read_fd);os.close(write_fd)
        result=dict(user_fault_reentry=True,repeated_read_reentry=True,unaligned_read=True,pinned_source=True,reused_content=True)
    else:raise ValueError(action)
    after=resource.getrusage(resource.RUSAGE_SELF)
    return dict(result,elapsed_ns=time.perf_counter_ns()-started,
        user_ns=round((after.ru_utime-before.ru_utime)*1e9),
        system_ns=round((after.ru_stime-before.ru_stime)*1e9),
        minor_faults=after.ru_minflt-before.ru_minflt,major_faults=after.ru_majflt-before.ru_majflt)
