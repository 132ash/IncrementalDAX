"""Active-time replay and one-second guest writeback samples."""
import ctypes as C
import hashlib
from pathlib import Path
import threading
import time
from writeback import snapshot


class Trajectory:
    def __init__(self, root, mode, control, view, emit):
        self.lib = C.CDLL('/host/build/continuous.so')
        self.lib.trace_open.argtypes = [C.c_char_p]
        self.lib.trace_open.restype = C.c_void_p
        self.lib.trace_run.argtypes = [C.c_void_p, C.c_double, C.c_int]
        self.lib.trace_touch.argtypes = [C.c_void_p, C.c_int]
        self.lib.trace_touch.restype = C.c_uint64
        self.lib.trace_verify.argtypes = [C.c_void_p]
        self.lib.trace_close.argtypes = [C.c_void_p]
        self.lib.trace_bytes.argtypes = [C.c_void_p]
        self.lib.trace_bytes.restype = C.c_uint64
        self.lib.trace_mapping_count.argtypes = [C.c_void_p]
        self.lib.trace_mapping_count.restype = C.c_uint
        self.lib.trace_mapping_address.argtypes = [C.c_void_p, C.c_int]
        self.lib.trace_mapping_address.restype = C.c_size_t
        self.lib.trace_mapping_length.argtypes = [C.c_void_p, C.c_int]
        self.lib.trace_mapping_length.restype = C.c_size_t
        self.handle = self.lib.trace_open(str(root).encode())
        if not self.handle:
            raise RuntimeError('cannot open continuous workload')
        self.root = Path(root)
        self.mode, self.control, self.view, self.emit = mode, control, view, emit
        self.active_seconds = 0
        self.elapsed_seconds = 0
        self.prepare_drain_ms = 0
        self.last_prepare_drain_ms = 0

    def run(self, seconds, generation, prepare=None):
        stop = threading.Event()
        errors = []
        def sample():
            try:
                while not stop.wait(1):
                    self.emit('SAMPLE', dict(generation=generation, guest_ns=time.monotonic_ns(),
                        writeback=snapshot(self.control, self.view) if self.control is not None else None))
                    if prepare:
                        prepare()
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=sample)
        thread.start()
        try:
            started = time.monotonic_ns()
            error = self.lib.trace_run(self.handle, seconds, self.mode == 'burst')
            if error:
                raise OSError(error, 'trajectory failed')
            self.active_seconds += seconds
        finally:
            stop.set()
            # The sample/STAGE peer owns the control stream until it joins.
            # PREPARE, DETACH and FINISH start only after this boundary.
            drain_start = time.monotonic_ns()
            thread.join()
            self.last_prepare_drain_ms = (time.monotonic_ns() - drain_start) / 1e6
            self.prepare_drain_ms += self.last_prepare_drain_ms
            self.elapsed_seconds += (time.monotonic_ns() - started) / 1e9
        if errors:
            raise errors[0]

    def touch(self, hot=False):
        return self.lib.trace_touch(self.handle, hot)

    def mappings(self):
        return [(self.lib.trace_mapping_address(self.handle, index),
                 self.lib.trace_mapping_length(self.handle, index))
                for index in range(self.lib.trace_mapping_count(self.handle))]

    def verify(self):
        error = self.lib.trace_verify(self.handle)
        if error:
            raise OSError(error, 'trajectory contents changed across checkpoint')

    def hashes(self):
        result = {}
        for index in range(4):
            name = f'p08-data-{index}'
            with (self.root / name).open('rb') as source:
                result[name] = hashlib.sha256(source.read(8 << 20)).hexdigest()
        return result

    def bytes(self):
        return self.lib.trace_bytes(self.handle)

    def close(self):
        self.lib.trace_close(self.handle)
