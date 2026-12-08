"""Separate warm/cold-source read evidence; no profiler or tool timing claims."""
import ctypes as C
import os
from pathlib import Path
import resource
import time

FILES = []
BUFFER = None
LIBC = C.CDLL(None, use_errno=True)
LIBC.pread.argtypes = [C.c_int, C.c_void_p, C.c_size_t, C.c_longlong]
LIBC.pread.restype = C.c_ssize_t


def command(root, request):
    global BUFFER
    action = request['action']
    if action == 'open':
        if FILES:
            raise ValueError('probe already open')
        for name in request['files']:
            path = Path(name)
            if path.is_absolute() or '..' in path.parts:
                raise ValueError('relative probe file required')
            fd = os.open(root/path, os.O_RDONLY)
            size = os.fstat(fd).st_size
            if not 4096 <= size <= 65536 or sum(len(v) for _,v in FILES)+size > 4 << 20:
                os.close(fd)
                continue
            FILES.append((fd, os.pread(fd,size,0)))
        BUFFER = C.create_string_buffer(65536)
        return dict(files=len(FILES),bytes=sum(len(v) for _,v in FILES))
    if action == 'read':
        repetitions = request['repetitions']
        if not FILES or not 1 <= repetitions <= 256:
            raise ValueError('bounded nonempty probe required')
        before=resource.getrusage(resource.RUSAGE_SELF)
        started=time.perf_counter_ns()
        for _ in range(repetitions):
            for fd,value in FILES:
                count=LIBC.pread(fd,BUFFER,len(value),0)
                if count != len(value):
                    raise RuntimeError(('short probe read',count,C.get_errno()))
        elapsed=time.perf_counter_ns()-started
        after=resource.getrusage(resource.RUSAGE_SELF)
        for fd,value in FILES:
            assert os.pread(fd,len(value),0)==value
        return dict(reads=repetitions*len(FILES),bytes=repetitions*sum(len(v) for _,v in FILES),
            elapsed_ns=elapsed,user_ns=round((after.ru_utime-before.ru_utime)*1e9),
            system_ns=round((after.ru_stime-before.ru_stime)*1e9),
            minor_faults=after.ru_minflt-before.ru_minflt,major_faults=after.ru_majflt-before.ru_majflt,
            byte_equal=True)
    if action == 'close':
        for fd,_ in FILES:
            os.close(fd)
        FILES.clear();BUFFER=None
        return dict(closed=True)
    raise ValueError(action)
