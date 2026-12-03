"""Mechanism workloads shared by the selected baseline and candidate guests."""
import os
import mmap
import resource
import time
from pathlib import Path

HOT_MAPPINGS=[]


def command(root,request,native):
    if request['action']=='k3-audit':
        from native_e2_guest import dump_ranges, layout, status
        files=[]
        for n in range(2048):
            path=root/'lightweight-k3'/str(n)
            files.append(dict(file=n,**status(path),ranges=dump_ranges(path,2),
                layout=layout(path)))
        return dict(files=files,shared_pages=sum(r['shared_pages'] for r in files),
            private_pages=sum(r['private_pages'] for r in files))
    if request['action']=='trace-functions':
        from lightweight_diagnostics_guest import functions
        return functions(request['enabled'])
    if request['action']=='trace-schedule':
        from lightweight_diagnostics_guest import schedule
        return schedule(request['enabled'])
    if request['action']=='boot-log':
        import subprocess
        return dict(dmesg=subprocess.run(['dmesg'],text=True,capture_output=True,check=True).stdout,
                    uptime=Path('/proc/uptime').read_text().strip(),
                    stat=Path('/proc/stat').read_text(),monotonic_ns=time.monotonic_ns())
    if request['action'].startswith('k2-'):
        from lightweight_small_guest import command as small_command
        return small_command(root,request)
    directory=root/'lightweight-k1'
    action=request['action']
    before=resource.getrusage(resource.RUSAGE_SELF)
    started=time.perf_counter_ns()
    if action=='create':
        directory.mkdir()
        for n in range(10000):(directory/str(n)).write_bytes(b'Q'*4096)
        result=dict(files=10000,bytes=10000*4096)
    elif action=='close':
        count=len(HOT_MAPPINGS)
        for view in HOT_MAPPINGS:view.close()
        HOT_MAPPINGS.clear()
        result=dict(closed_mappings=count)
    elif action=='visit':
        for view in HOT_MAPPINGS:view.close()
        HOT_MAPPINGS.clear()
        os.sync()
        Path('/proc/sys/vm/drop_caches').write_text('3')
        history=request['history'];pending=request['pending'];byte=request['byte']
        if history not in (1000,10000) or pending not in (100,1000):raise ValueError('K1 dimensions')
        for n in range(history):
            with (directory/str(n)).open('rb') as stream:
                data=stream.read()
                assert len(data)==4096 and len(set(data))==1
                os.posix_fadvise(stream.fileno(),0,0,os.POSIX_FADV_DONTNEED)
        for n in range(9900,10000):
            with (directory/str(n)).open('rb') as stream:
                view=mmap.mmap(stream.fileno(),4096,access=mmap.ACCESS_READ)
            assert view[:]==b'Q'*4096
            HOT_MAPPINGS.append(view)
        block=bytes([byte])*4096
        for n in range(pending):
            fd=os.open(directory/str(n),os.O_RDWR)
            try:assert os.pwrite(fd,block,0)==4096
            finally:os.close(fd)
        result=dict(history=history,pending=pending,hot_files=100,byte_equal=True)
    elif action=='repeat':
        for repeat in range(20):
            for n in range(9900,10000):assert (directory/str(n)).read_bytes()==b'Q'*4096
        result=dict(reads=2000,bytes=2000*4096,byte_equal=True)
    elif action=='verify':
        for n in range(request['pending']):
            assert (directory/str(n)).read_bytes()==bytes([request['byte']])*4096
        result=dict(files=request['pending'],byte_equal=True)
    elif action=='census':
        from native_e2_guest import status
        ordinary=shared=0
        for n in range(10000):
            value=status(directory/str(n))
            ordinary+=bool(value['private_pages']);shared+=bool(value['shared_pages'])
        result=dict(ordinary_files=ordinary,shared_files=shared)
    else:raise ValueError(action)
    after=resource.getrusage(resource.RUSAGE_SELF)
    return dict(result,elapsed_ns=time.perf_counter_ns()-started,
        user_ns=round((after.ru_utime-before.ru_utime)*1e9),
        system_ns=round((after.ru_stime-before.ru_stime)*1e9),
        minor_faults=after.ru_minflt-before.ru_minflt,major_faults=after.ru_majflt-before.ru_majflt)
