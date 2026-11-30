"""Persistent aliases and byte comparisons for the native mapping experiments."""
import ctypes as C
import fcntl
import errno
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
    result = dict(zip(('ranges','range_bytes','source_bytes','batches','prepared_pages',
        'prefetch_bytes','prefetch_hit_bytes','queue_bytes'),struct.unpack('=8Q',data)))
    try:
        with open('/dev/idax-control','rb') as control:
            data = bytearray(64)
            fcntl.ioctl(control, 0x80404930, data, True)
        result.update(zip(('direct_pages','demand_requests','waits','wait_ns','merged_requests',
            'inflight_bytes','peak_inflight_bytes','completion_irq'),struct.unpack('=8Q',data)))
    except OSError as error:
        if error.errno != errno.ENOTTY:
            raise
    return result


def close_all():
    for row in FILES.values():
        for view in row['views']:
            view.close()
        os.close(row['fd'])
    FILES.clear()


def lifecycle(path, stage):
    """Two independent streams, aliases, write/truncate, and post-reclaim read."""
    from concurrent.futures import ThreadPoolExecutor
    if stage == 'open':
        fd = os.open(path, os.O_RDWR)
        views = [mmap.mmap(fd, 0, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)
                 for _ in range(2)]
        FILES[str(path)] = dict(fd=fd, views=views, changes=[])
        def read_stream(which):
            if which:
                with path.open('rb') as stream:
                    while block := stream.read(65536):
                        assert block == b'Q' * len(block)
            else:
                LIB.idax_mapping_scan(C.addressof(C.c_char.from_buffer(views[0])), len(views[0]) // 4096, None)
                assert views[0][:] == b'Q' * len(views[0])
            return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert all(pool.map(read_stream, range(2)))
        assert os.pwrite(fd, b'R' * 4096, 4096) == 4096
        os.fsync(fd)
        for view in views:
            assert view[4096:8192] == b'R' * 4096
            view.close()
        size = path.stat().st_size // 2
        os.ftruncate(fd, size)
        assert os.pread(fd, 4096, size) == b''
        views = [mmap.mmap(fd, size, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)
                 for _ in range(2)]
        FILES[str(path)]['views'] = views
        FILES[str(path)]['changes'] = [(4096, 4096, ord('R'))]
        os.fsync(fd)
        return dict(two_readers=True, modified_bytes=4096, truncate_bytes=size)
    row = FILES[str(path)]
    expected = bytearray(b'Q' * path.stat().st_size)
    expected[4096:8192] = b'R' * 4096
    for view in row['views']:
        assert view[:] == expected
    with path.open('rb') as stream:
        assert stream.read() == expected
    return dict(post_reclaim_aliases=2, reopen_verified_bytes=len(expected))


def command(root, request, native):
    path = root / request.get('file','shared')
    op = request['operation'][8:]
    key = str(path)
    if op == 'lifecycle':
        return lifecycle(path, request['stage'])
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
        previous=FILES.pop(key,None)
        if previous:
            for view in previous['views']:view.close()
            os.close(previous['fd'])
        fd = os.open(path, os.O_RDWR)
        views = [mmap.mmap(fd, 0, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)
            for _ in range(request.get('aliases',2))]
        FILES[key] = dict(fd=fd,views=views,changes=previous['changes'] if previous else [])
        cold=None
        if request.get('verify_cold'):
            from native_e2_guest import cold_residency
            cold=cold_residency(fd)
        return dict(bytes=path.stat().st_size,aliases=len(views),cold=cold)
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
