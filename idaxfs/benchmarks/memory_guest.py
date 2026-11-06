"""Hold the same file in every guest, then overwrite 4 MiB independently."""
import ctypes as C
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
sys.path.insert(0, '/host/benchmarks')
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


def report(stage):
    with open('/proc/self/pagemap', 'rb', buffering=0) as pm:
        entries = struct.unpack(f'{size // PAGE}Q', os.pread(pm.fileno(), size // PAGE * 8, mapping.address // PAGE * 8))
    assert all(e >> 63 and e & ((1 << 55) - 1) for e in entries)
    resident = (C.c_ubyte * (size // PAGE))()
    assert C.CDLL(None).mincore(C.c_void_p(mapping.address), C.c_size_t(size), resident) == 0
    assert all(v & 1 for v in resident)
    meminfo = {k: int(v.split()[0]) * 1024 for k, v in
               (line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines()) if v.strip().endswith('kB')}
    print('MEMORY_' + stage, json.dumps(dict(gfns=[e & ((1 << 55) - 1) for e in entries],
        resident_pages=sum(v & 1 for v in resident), meminfo=meminfo, stream_reads=stream_reads,
        upper=a10.status(control, view) if idax else None)), flush=True)


# The initial full-byte oracle is outside the memory observation; release its buffer.
data = mapping.read()
assert data == b'Q' * size
del data
report('SHARED')
wait_file(work / 'cow.json')
value = bytes([65 + config['child']]) * PAGE
for offset in range(0, 4 << 20, PAGE):
    assert os.pwrite(fd, value, offset) == PAGE
os.fsync(fd)
data = mapping.read()
assert data[:4 << 20] == value * 1024 and data[4 << 20:] == b'Q' * (size - (4 << 20))
del data
report('PRIVATE')
if config.get('inplace_seal'):
    wait_file(work / 'seal.json')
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
    report('SEALED')
    wait_file(work / 'next.json')
    for offset in range(0, 4 << 20, PAGE):
        assert os.pwrite(fd, bytes([97 + config['child']]) * PAGE, offset) == PAGE
    os.fsync(fd)
    data = mapping.read()
    assert data[:4 << 20] == bytes([97 + config['child']]) * (4 << 20)
    assert data[4 << 20:] == b'Q' * (size - (4 << 20))
    del data
    report('NEXT')
wait_file(work / 'done.json')
mapping.close()
os.close(fd)
run('umount', str(root))
if idax:
    destroy(control, view)
    os.close(control)
