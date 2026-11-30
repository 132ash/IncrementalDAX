"""Startup input accounting and verified per-file cold state."""
import json
import os
from pathlib import Path


def cold_file(path):
    from prepare import cached_bytes
    path = Path(path)
    with path.open('rb') as stream:
        os.fsync(stream.fileno())
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    resident = cached_bytes(path)
    if resident:
        raise RuntimeError(dict(path=str(path), resident_bytes=resident))
    return dict(path=str(path), bytes=path.stat().st_size, resident_bytes=resident)


def read_manifest(path):
    return json.loads(Path(path).read_text())
