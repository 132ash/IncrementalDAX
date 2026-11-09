"""Guest per-epoch writeback counters; no full event tracing in timed runs."""
import ctypes as C
import fcntl

FIELDS = ('rounds', 'submitted_pages', 'completed_pages', 'redirtied_pages',
          'errors', 'wait_ns', 'work_ns', 'last_start_ns', 'last_end_ns',
          'snapshot_ns', 'submit_ns', 'bio_wait_ns')
SOURCES = ('background', 'fsync', 'pressure', 'checkpoint')
TOP = ('dirty_pages', 'oldest_dirty_ms', 'queued_pages', 'completed_sequence',
       'durable_sequence', 'flushes', 'flush_ns', 'wrprotect_pages', 'wrprotect_ns')


class Source(C.Structure):
    _fields_ = [(key, C.c_uint64) for key in FIELDS]


class Stats(C.Structure):
    _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32)] + [
        (key, C.c_uint64) for key in TOP] + [('source', Source * 4)]


def snapshot(control, view):
    value = Stats(id=view)
    fcntl.ioctl(control, (3 << 30) | (C.sizeof(value) << 16) | (ord('I') << 8) | 19, value)
    return {key: getattr(value, key) for key in TOP} | dict(source={
        name: {key: getattr(value.source[i], key) for key in FIELDS}
        for i, name in enumerate(SOURCES)})
