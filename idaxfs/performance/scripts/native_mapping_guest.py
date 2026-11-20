"""Persistent aliases and byte comparisons for the native mapping experiments."""
import ctypes as C
import fcntl
import mmap
import os
from pathlib import Path
import resource
import shutil
import struct
import time
from native_e2_guest import ranges, profile

shutil.copyfile('/host/build/native-mapping-probe.so', '/run/native-mapping-probe.so')
LIB = C.CDLL('/run/native-mapping-probe.so')
LIB.idax_mapping_scan.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]
LIB.idax_mapping_scan.restype = None
FILES = {}


def counters():
    with open('/dev/idax-control','rb') as control:
        data = bytearray(64)
        fcntl.ioctl(control, 0x8040492f, data, True)
    return dict(zip(('ranges','range_bytes','source_bytes','batches','prepared_pages',
        'prefetch_bytes','prefetch_hit_bytes','queue_bytes'),struct.unpack('=8Q',data)))


def close_all():
    for row in FILES.values():
        for view in row['views']:
            view.close()
        os.close(row['fd'])
    FILES.clear()


def command(root, request, native):
    path = root / request.get('file','shared')
    op = request['operation'][8:]
    key = str(path)
    if op == 'ready':
        LIB.idax_mapping_scan(None, 0, None)
        return dict(probe_ready=True)
    if op == 'geometry':
        for device in Path('/sys/bus/pci/devices').iterdir():
            if (device/'vendor').read_text().strip()=='0x1b36' and (device/'device').read_text().strip()=='0x0015':
                first,last,_ = (int(v,16) for v in (device/'resource').read_text().splitlines()[2].split())
                return dict(gpa=first,length=last-first+1)
        return {}
    if op == 'open':
        fd = os.open(path, os.O_RDWR)
        views = [mmap.mmap(fd, 0, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)
            for _ in range(request.get('aliases',2))]
        FILES[key] = dict(fd=fd,views=views,changes=[])
        return dict(bytes=path.stat().st_size,aliases=len(views))
    if op == 'counters':
        return dict(file=ranges(path),device=counters()) if native else {}
    if op == 'close':
        row = FILES.pop(key)
        for view in row['views']: view.close()
        os.close(row['fd'])
        return dict(closed=True)
    row = FILES[key]
    if op == 'scan':
        view = row['views'][request.get('alias',0)]
        order = request.get('pages')
        indices = (C.c_uint32 * len(order))(*order) if order else None
        address = C.addressof(C.c_char.from_buffer(view))
        before = resource.getrusage(resource.RUSAGE_SELF)
        started = time.perf_counter_ns()
        LIB.idax_mapping_scan(address, len(order) if order else len(view)//4096, indices)
        elapsed = time.perf_counter_ns() - started
        after = resource.getrusage(resource.RUSAGE_SELF)
        return dict(elapsed_ns=elapsed,pages=len(order) if order else len(view)//4096,
            minor_faults=after.ru_minflt-before.ru_minflt,major_faults=after.ru_majflt-before.ru_majflt,
            user_ns=round((after.ru_utime-before.ru_utime)*1e9),
            system_ns=round((after.ru_stime-before.ru_stime)*1e9),
            voluntary_switches=after.ru_nvcsw-before.ru_nvcsw,involuntary_switches=after.ru_nivcsw-before.ru_nivcsw)
    if op == 'write':
        before_profile=profile() if request.get('profile') else None
        offsets = request.get('offsets',[request.get('offset',0)])
        size, byte = request['bytes'],request['byte']
        data = bytes([byte])*min(size,1<<20)
        started = time.perf_counter_ns()
        for offset in offsets:
            for n in range(0,size,len(data)):
                part = data[:min(len(data),size-n)]
                assert os.pwrite(row['fd'],part,offset+n)==len(part)
            row['changes'].append((offset,size,byte))
        written = time.perf_counter_ns()
        if request.get('sync'): os.fsync(row['fd'])
        result=dict(write_ns=written-started,sync_ns=time.perf_counter_ns()-written)
        if before_profile:
            result['kernel_profile']={k:v-before_profile[k] for k,v in profile().items()}
        return result
    if op == 'verify':
        # Reopen independently and compare every byte, outside the timed scans.
        fd = os.open(path,os.O_RDONLY)
        try:
            for offset in range(0,path.stat().st_size,1<<20):
                size = min(1<<20,path.stat().st_size-offset)
                expected = bytearray(b'Q'*size)
                for start,length,byte in row['changes']:
                    begin,end = max(offset,start),min(offset+size,start+length)
                    if begin<end: expected[begin-offset:end-offset]=bytes([byte])*(end-begin)
                assert os.pread(fd,size,offset)==expected,(path,offset,'reopen')
                for view in row['views']:
                    assert view[offset:offset+size]==expected,(path,offset,'alias')
        finally:
            os.close(fd)
        return dict(verified_bytes=path.stat().st_size,aliases=len(row['views']),reopen=True)
    raise ValueError(op)
