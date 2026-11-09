"""Read host counters and explicitly evict only this experiment's layer files."""
import os
import ctypes as C
import mmap
from pathlib import Path
import subprocess
import time


def observe(value, work, monitor, service):
    observation = dict(value, host_monotonic_ns=time.monotonic_ns())
    if os.environ.get('IDAX_ISOLATED_IO_ACCOUNTING') == '1':
        group = Path('/sys/fs/cgroup') / Path('/proc/self/cgroup').read_text().strip().split('::', 1)[1].lstrip('/')
        assert group.name.startswith('idax-memory-'), group
        observation['io_cgroup'] = str(group)
        observation['cgroup_io'] = {parts[0]: {k: int(v) for k, v in
            (field.split('=') for field in parts[1:])} for parts in
            (line.split() for line in (group/'io.stat').read_text().splitlines())}
    if value['phase'] == 'cold-reset' or value['workload'].startswith('stream_'):
        # The fresh workload has not touched its target. Existing metadata
        # mappings may remain resident; retain the measured residual explicitly.
        identities = {}
        for path in sorted(set(p.resolve() for p in work.rglob('*.data') if p.is_file())):
            stat = path.stat()
            identities.setdefault((stat.st_dev, stat.st_ino), path)
        paths = list(identities.values())
        observation['backing_cache_inode_deduplicated'] = True
        if value['phase'] == 'cold-reset':
            for path in paths:
                with path.open('rb') as stream:
                    os.fsync(stream.fileno())
                    os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        observation['backing_cache'] = []
        for path in paths:
            size = path.stat().st_size
            pages = (size + 4095) // 4096
            resident = (C.c_ubyte * pages)()
            if size:
                with path.open('rb') as stream, mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_COPY) as mapping:
                    buf = (C.c_char * size).from_buffer(mapping)
                    assert C.CDLL(None).mincore(C.c_void_p(C.addressof(buf)), C.c_size_t(size), resident) == 0
                    del buf
            stat = path.stat()
            observation['backing_cache'].append(dict(path=str(path), device=stat.st_dev, inode=stat.st_ino, bytes=size,
                resident_pages=sum(v & 1 for v in resident)))
    observation['processes'] = monitor.read(boundary=True)
    names = ('pf_taken', 'pf_guest', 'remote_tlb_flush')
    counts = subprocess.check_output(['sudo', '-n', 'cat',
        *(f'/sys/kernel/debug/kvm/{name}' for name in names)], text=True).split()
    observation['kvm'] = dict(zip(names, map(int, counts)))
    if service:
        observation['service'] = service.call('metrics')
    return observation
