"""Bounded host-only preparation of writable upper ranges before publication.

These mappings never enter the QEMU aperture. Final binding still requires the
sealed file, its lease, the final receipt set and an actual VMM acknowledgement.
"""
import ctypes
import mmap
import os
import threading
import time

from bindings import require

LIBC = ctypes.CDLL(None, use_errno=True)
LIBC.mmap.restype = ctypes.c_void_p
LIBC.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_longlong]
LIBC.mlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
LIBC.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]


class StagedUpper:
    def __init__(self, service, budget=8 << 20):
        self.service, self.budget = service, budget
        self.ranges = {}
        self.identity = None
        self.latest = {}
        self.error = None
        self.stop = threading.Event()
        self.metrics = dict(polls=0, prepared_bytes=0, peak_locked_bytes=0, cpu_seconds=0)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _update(self, status):
        identity = status['identity']
        if self.identity != identity:
            self._release()
            self.latest.clear()
            self.identity = identity
        offsets = []
        for page in status['pages']:
            require(page['identity'] == identity, 'receipt belongs to another upper')
            old = self.latest.get(page['logical'])
            require(old is None or page['sequence'] >= old['sequence'], 'late receipt')
            require(old is None or page['sequence'] != old['sequence'] or page == old, 'conflicting receipt replay')
            self.latest[page['logical']] = page
            if page['offset'] is not None:
                require(page['offset'] >= 4096 and page['offset'] % 4096 == 0, 'invalid payload location')
                offsets.append(page['offset'])
        require(len(set(offsets)) == len(offsets), 'overlapping page allocations')
        runs = []
        for offset in sorted(offsets):
            if runs and sum(runs[-1]) == offset:
                runs[-1][1] += 4096
            else:
                runs.append([offset, 4096])
        require(sum(length for _, length in runs) <= self.budget, 'upper warmup budget exhausted before seal')
        wanted = {tuple(run) for run in runs}
        for key in set(self.ranges) - wanted:
            LIBC.munmap(self.ranges.pop(key), key[1])
        fd = os.open(status['path'], os.O_RDONLY)
        try:
            metadata = os.fstat(fd)
            require((metadata.st_dev, metadata.st_ino) == (identity['device'], identity['inode']), 'upper identity changed')
            for offset, length in sorted(wanted - set(self.ranges)):
                address = LIBC.mmap(None, length, mmap.PROT_READ, mmap.MAP_SHARED, fd, offset)
                if address == ctypes.c_void_p(-1).value:
                    raise OSError(ctypes.get_errno(), 'stage mmap')
                if LIBC.mlock(address, length):
                    LIBC.munmap(address, length)
                    raise OSError(ctypes.get_errno(), 'stage mlock budget')
                self.ranges[offset, length] = address
                self.metrics['prepared_bytes'] += length
            self.metrics['peak_locked_bytes'] = max(self.metrics['peak_locked_bytes'], sum(k[1] for k in self.ranges))
        finally:
            os.close(fd)
        self.metrics['polls'] += 1

    def _run(self):
        while not self.stop.wait(.05):
            started = time.thread_time()
            try:
                self._update(self.service.call('status'))
            except Exception as error:
                self.error = error
                break
            finally:
                self.metrics['cpu_seconds'] += time.thread_time() - started

    def finalize(self):
        self.stop.set()
        self.thread.join(timeout=65)
        require(not self.thread.is_alive(), 'staging worker did not drain')
        if self.error:
            raise self.error
        status = self.service.call('status')
        self._update(status)
        require(self.latest == {p['logical']: p for p in status['pages']}, 'incomplete final receipt set')
        return status

    def _release(self):
        for (_, length), address in self.ranges.items():
            LIBC.munmap(address, length)
        self.ranges.clear()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=65)
        require(not self.thread.is_alive(), 'staging worker is still active')
        self._release()
