"""Hold the same file in every guest, then overwrite 4 MiB independently."""
import ctypes as C
import fcntl
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
sys.path.insert(0, '/host/benchmarks/support')
from guest_api import a10, a11
from guest_test import PAGE, create, destroy, wait_file, run, ioctl

params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
work = Path('/host') / params['idax.run']
config = wait_file(work / 'config.json')
idax = config['system'] == 'idax'
control = os.open('/dev/idax-control', os.O_RDWR) if idax else None
if idax:
    view = create(control, wait_file(work / 'table1.json'))
    a10.attach(control, view, '/dev/vdb')
    class Resident(C.Structure):
        _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('capacity', C.c_uint64)]
    ioctl(control, 14, Resident(view, 0, 32768), False)
    if config.get('inplace_seal'):
        import importlib.util
        spec = importlib.util.spec_from_file_location('seal_api', '/host/tests/guest/seal/guest_test.py')
        seal = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(seal)
        seal.attach(control, view, wait_file(work / 'pool1.json'))
device = f'/dev/idax{view}' if idax else '/dev/vdb'
root = a10.mount(device, 'memory', reference=not idax)
fd = os.open(root / 'bench', os.O_RDWR)
size = os.fstat(fd).st_size
stream = subprocess.run(['/host/build/stream-read', str(root / 'bench')],
    check=True, capture_output=True, text=True)
stream_reads = [json.loads(line) for line in stream.stdout.splitlines()]
mapping = a11.Shared(fd, size)
preparation = {}
private_bytes = config.get('private_bytes', 4 << 20)


def report(stage):
    length = size if mapping is not None else 0
    with open('/proc/self/pagemap', 'rb', buffering=0) as pm:
        entries = struct.unpack(f'{length // PAGE}Q', os.pread(pm.fileno(), length // PAGE * 8, mapping.address // PAGE * 8)) if length else ()
    assert all(e >> 63 and e & ((1 << 55) - 1) for e in entries)
    resident = (C.c_ubyte * (length // PAGE))()
    if length:
        assert C.CDLL(None).mincore(C.c_void_p(mapping.address), C.c_size_t(length), resident) == 0
    assert all(v & 1 for v in resident)
    meminfo = {k: int(v.split()[0]) * 1024 for k, v in
               (line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines()) if v.strip().endswith('kB')}
    from write_diagnostics import WriteDiagnostic
    transition = WriteDiagnostic(None, {}, fd, mapping, size, idax, None, control, view if idax else None).transition_stats()
    metadata_bytes = None
    if idax:
        statistics = bytearray(120)
        struct.pack_into('=I', statistics, 0, view)
        fcntl.ioctl(control, (3<<30)|(120<<16)|(ord('I')<<8)|16, statistics, True)
        metadata_bytes = sum(struct.unpack_from('=2Q', statistics, 104))
    if config.get('prepare_percent') is not None:
        if stage == 'POOL_READY':
            assert transition['pending'] == preparation['prepared_pages']
        if stage == 'PRIVATE':
            assert transition['pending'] == preparation['prepared_pages'] - private_bytes // PAGE
        if stage == 'SEALED' or (stage == 'POOL_RELEASED' and config['release_action'] == 'cancel'):
            assert transition['pending'] == 0
    print('MEMORY_' + stage, json.dumps(dict(gfns=[e & ((1 << 55) - 1) for e in entries],
        preparation=preparation, transition=transition, metadata_bytes=metadata_bytes,
        resident_pages=sum(v & 1 for v in resident), meminfo=meminfo, stream_reads=stream_reads,
        upper=a10.status(control, view) if idax else None)), flush=True)


# The initial full-byte oracle is outside the memory observation; release its buffer.
data = mapping.read()
assert data == b'Q' * size
del data
report('SHARED')
if config.get('prepare_percent') is not None:
    wait_file(work / 'prepare.json')
    prepare_bytes = size * config['prepare_percent'] // 100
    ranges = []
    if prepare_bytes:
        request = bytearray(32 + 56 * 256)
        struct.pack_into('=QQIIII', request, 0, 0, prepare_bytes, 0, 0, 256, 0)
        fcntl.ioctl(fd, 0xc020660b, request, True)
        for i in range(struct.unpack_from('=I', request, 20)[0]):
            logical, physical, length = struct.unpack_from('=QQQ', request, 32 + 56*i)
            if logical < prepare_bytes:
                ranges.append([physical, min(length, prepare_bytes-logical)])
        assert sum(r[1] for r in ranges) == prepare_bytes
    print('MEMORY_RANGES', json.dumps(dict(ranges=ranges)), flush=True)
    started = time.perf_counter_ns()
    host = wait_file(work / 'pool-prepared.json')
    binding = wait_file(work / 'pool1.json')
    prepared_pages = 0
    cpu = time.thread_time_ns()
    for batch in host['batches']:
        for r in batch['ranges']:
            data = bytearray(struct.pack('=II6Q', view, 0, binding['index'], binding['generation'], r['offset'], r['length'], 0, 0))
            fcntl.ioctl(control, (3<<30)|(56<<16)|(ord('I')<<8)|32, data, True)
            prepared_pages += struct.unpack_from('=Q', data, 40)[0]
    preparation.update(requested_bytes=prepare_bytes, prepared_pages=prepared_pages,
        elapsed_ms=(time.perf_counter_ns()-started)/1e6, guest_cpu_ms=(time.thread_time_ns()-cpu)/1e6)
    assert prepared_pages * PAGE == prepare_bytes
    assert mapping.read() == b'Q' * size
    report('POOL_READY')
wait_file(work / 'cow.json')
value = bytes([65 + config['child']]) * PAGE
for offset in range(0, private_bytes, PAGE):
    assert os.pwrite(fd, value, offset) == PAGE
os.fsync(fd)
data = mapping.read()
assert data[:private_bytes] == value * (private_bytes // PAGE) and data[private_bytes:] == b'Q' * (size - private_bytes)
del data
report('PRIVATE')
if config.get('prepare_percent') is not None:
    wait_file(work / 'release.json')
    action = config['release_action']
    tick = time.perf_counter_ns()
    if action == 'cancel':
        for offset, length in ranges:
            for start in range(offset, offset+length, 16 << 20):
                data = bytearray(struct.pack('=II6Q', view, 0, binding['index'], binding['generation'], start, min(16 << 20, offset+length-start), 0, 0))
                fcntl.ioctl(control, (3<<30)|(56<<16)|(ord('I')<<8)|33, data, True)
    if action in ('unmap', 'punch', 'truncate'):
        mapping.close()
        mapping = None
    if action == 'punch' and private_bytes < size:
        libc = C.CDLL(None, use_errno=True)
        libc.fallocate.argtypes = (C.c_int, C.c_int, C.c_longlong, C.c_longlong)
        assert libc.fallocate(fd, 3, private_bytes, size-private_bytes) == 0
    if action == 'truncate':
        os.ftruncate(fd, private_bytes)
        size = private_bytes
    if action == 'pressure':
        # Target a bounded guest-only anonymous allocation, then release it.
        available = int(next(s.split()[1] for s in Path('/proc/meminfo').read_text().splitlines() if s.startswith('MemAvailable:'))) * 1024
        pressure_bytes = max(0, available - (96 << 20))
        import mmap
        def reclaim_stats():
            return {k: int(v) for k, v in (s.split() for s in Path('/proc/vmstat').read_text().splitlines())
                    if k.startswith(('pgscan', 'pgsteal', 'allocstall'))}
        before_reclaim = reclaim_stats()
        with mmap.mmap(-1, pressure_bytes) as pressure:
            for offset in range(0, pressure_bytes, PAGE):
                pressure[offset] = 1
        preparation['pressure_bytes'] = pressure_bytes
        preparation['reclaim_delta'] = {k: v-before_reclaim[k] for k, v in reclaim_stats().items()}
    os.fsync(fd)
    preparation['release_ms'] = (time.perf_counter_ns()-tick)/1e6
    report('POOL_RELEASED')
if config.get('inplace_seal'):
    wait_file(work / 'seal.json')
    if mapping is None and size:
        mapping = a11.Shared(fd, size)
        mapping.read()
    before = [mapping.pfn(i) for i in range(size // PAGE)]
    prep = seal.command(control, 24, view, 2, fd=fd)
    print('MEMORY_PREPARED', json.dumps(dict(count=prep.count)), flush=True)
    frame = wait_file(work / 'reserved.json')
    class Range(C.Structure):
        _fields_ = [('extent', seal.Extent), ('physical', C.c_uint64)]
    ranges = (Range * len(frame['ranges']))(*[Range(seal.Extent(*r[:5]), r[5]) for r in frame['ranges']])
    seal.command(control, 20, view, 2, entries=C.addressof(ranges), count=len(ranges),
        scanned_inodes=frame['revision'], sealed_layer=frame['layer'])
    seal.command(control, 7, view, 2)
    print('MEMORY_DETACHED {}', flush=True)
    delta = wait_file(work / 'install.json')
    fresh = os.open('/dev/vdb', os.O_RDWR)
    seal.command(control, 21, view, 2, fd=fresh, count=prep.count,
        scanned_inodes=frame['revision'], sealed_layer=delta['sealed_layer'])
    os.close(fresh)
    seal.attach(control, view, delta['next_pool'])
    seal.command(control, 10, view, 2)
    assert [mapping.pfn(i) for i in range(size // PAGE)] == before
elif config.get('baseline_seal'):
    wait_file(work / 'seal.json')
    mountfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.ioctl(mountfd, 0xc0045877, 0)
    print('MEMORY_PREPARED {}', flush=True)
    wait_file(work / 'install.json')
    fcntl.ioctl(mountfd, 0xc0045878, 0)
    os.close(mountfd)
if config.get('inplace_seal') or config.get('baseline_seal'):
    report('SEALED')
    wait_file(work / 'next.json')
    for offset in range(0, private_bytes, PAGE):
        assert os.pwrite(fd, bytes([97 + config['child']]) * PAGE, offset) == PAGE
    os.fsync(fd)
    data = mapping.read() if mapping else b''
    assert data[:private_bytes] == bytes([97 + config['child']]) * private_bytes
    assert data[private_bytes:] == (b'\0' if config.get('release_action') == 'punch' else b'Q') * (size - private_bytes)
    del data
    report('NEXT')
wait_file(work / 'done.json')
if mapping:
    mapping.close()
os.close(fd)
run('umount', str(root))
if idax:
    destroy(control, view)
    os.close(control)
