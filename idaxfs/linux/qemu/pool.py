"""Shared tmpfs epochs with stable QEMU addresses and explicit ownership."""
import os
import mmap
from pathlib import Path
import tempfile
import uuid
import time

from bindings import BindingManager, require

PREPARE_LIMIT = 16 << 20


def preparation_batches(ranges, length):
    """Validate the complete request, merge overlaps, then bound each batch."""
    merged = []
    for offset, size in sorted(ranges):
        require(type(offset) is int and type(size) is int and offset >= 0 and size > 0
                and (offset | size) % 4096 == 0 and offset < length and size <= length-offset,
                'invalid pool range')
        if merged and offset <= sum(merged[-1]):
            merged[-1][1] = max(sum(merged[-1]), offset+size)-merged[-1][0]
        else:
            merged.append([offset, size])
    require(bool(merged), 'empty pool preparation')
    batches, batch, used = [], [], 0
    for offset, size in merged:
        while size:
            n = min(size, PREPARE_LIMIT-used)
            split = n < size
            if split:
                aligned_end = (offset+n) & - (2 << 20)
                if aligned_end <= offset:
                    batches.append(batch); batch, used = [], 0
                    continue
                n = aligned_end-offset
            batch.append(dict(offset=offset, length=n))
            offset += n; size -= n; used += n
            if split or used == PREPARE_LIMIT:
                batches.append(batch); batch, used = [], 0
    if batch:
        batches.append(batch)
    return batches


class Pool:
    def __init__(self, length, directory=None, *, preserve_ept=False):
        require(type(length) is int and length > 0 and length % 4096 == 0,
                'pool length must be a positive page multiple')
        self.identity = uuid.uuid4().hex
        self.directory = Path(tempfile.mkdtemp(prefix='idax-pool-', dir=directory or '/dev/shm'))
        self.path = self.directory / self.identity
        self.fd = None
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.ftruncate(self.fd, length)
        except BaseException:
            self.close()
            raise
        self.length = length
        self.layer = (1 << 63) | (int(self.identity[:16], 16) >> 1)
        self.sealed = False
        self.preserve_ept = preserve_ept

    def bind(self, qmp, *, writable=False):
        require(not writable or not self.sealed, 'sealed epoch is read-only')
        require(writable or self.sealed, 'readers require a sealed epoch')
        manager = BindingManager(qmp)
        index, offset = manager._allocate(self.length, alignment=2 << 20)
        generation = manager.generations.get(index, 0) + 1
        fd = os.open(self.path, os.O_RDWR if writable else os.O_RDONLY)
        try:
            qmp.execute('getfd', {'fdname': 'idax-pool'}, fd)
            qmp.execute('x-idax-pool', dict(index=index, generation=generation,
                layer=self.layer, offset=offset, length=self.length, fdname='idax-pool', writable=writable))
        finally:
            os.close(fd)
        return next(b for b in qmp.execute('x-query-idax') if b['index'] == index)

    def seal(self, qmp, binding):
        request = dict(index=binding['index'], generation=binding['generation'])
        if self.preserve_ept:
            request['preserve-ept'] = True
        qmp.execute('x-idax-seal-pool', request)
        os.fchmod(self.fd, 0o400)
        readonly = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
        os.close(self.fd)
        self.fd = readonly
        self.sealed = True

    def prepare(self, qmp, binding, ranges, *, target='qemu', huge=False):
        require(not self.sealed and target in ('host', 'qemu', 'guest'), 'invalid preparation target')
        require(not huge or target == 'qemu', 'huge pages require QEMU preparation')
        batches = preparation_batches(ranges, self.length)
        live = next((b for b in qmp.execute('x-query-idax') if b['index'] == binding['index']), None)
        require(live is not None and live['generation'] == binding['generation']
                and live['layer'] == self.layer and live['length'] == self.length
                and live.get('writable') and live.get('pool'), 'stale pool preparation identity')
        before = os.fstat(self.fd).st_blocks * 512
        started = time.perf_counter_ns()
        rows = []
        for batch in batches:
            start = time.perf_counter_ns()
            if target == 'qemu':
                row = qmp.execute('x-idax-prepare-pool', dict(index=binding['index'],
                    generation=binding['generation'], layer=self.layer, ranges=batch, huge=huge))
            elif target == 'host':
                for r in batch:
                    with mmap.mmap(self.fd, r['length'], offset=r['offset']) as region:
                        region.madvise(23)  # MADV_POPULATE_WRITE
                row = dict(bytes=sum(r['length'] for r in batch))
            else:
                row = dict(bytes=0)
            rows.append(dict(row, ranges=batch, caller_ms=(time.perf_counter_ns()-start)/1e6))
        return dict(target=target, huge=huge, batches=rows,
                    elapsed_ms=(time.perf_counter_ns()-started)/1e6,
                    resident_before_bytes=before, resident_after_bytes=os.fstat(self.fd).st_blocks*512)

    def delta(self, generation, binding, logical_pages):
        require(self.sealed, 'pool publication requires sealing')
        return dict(generation=generation, length=self.length, delta=True, compact_extents=False,
            extents=[dict(logical=p, offset=binding['offset'] + p, length=4096,
                         binding=binding['index'], generation=binding['generation']) for p in logical_pages])

    def release_writeback_cache(self, durable_path):
        """After durable publication, the pool supplies live reads of this layer."""
        require(self.sealed, 'writeback cache release requires a sealed pool')
        with Path(durable_path).open('rb') as stream:
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.path.unlink(missing_ok=True)
        self.directory.rmdir()
