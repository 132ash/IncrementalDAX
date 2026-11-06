"""Shared tmpfs epochs with stable QEMU addresses and explicit ownership."""
import os
from pathlib import Path
import tempfile
import uuid

from bindings import BindingManager, require


class Pool:
    def __init__(self, length, directory=None, *, preserve_ept=False):
        self.identity = uuid.uuid4().hex
        self.directory = Path(tempfile.mkdtemp(prefix='idax-pool-', dir=directory or '/dev/shm'))
        self.path = self.directory / self.identity
        self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.ftruncate(self.fd, length)
        self.length = length
        self.layer = (1 << 63) | (int(self.identity[:16], 16) >> 1)
        self.sealed = False
        self.preserve_ept = preserve_ept

    def bind(self, qmp, *, writable=False):
        require(not writable or not self.sealed, 'sealed epoch is read-only')
        require(writable or self.sealed, 'readers require a sealed epoch')
        manager = BindingManager(qmp)
        index, offset = manager._allocate(self.length)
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
