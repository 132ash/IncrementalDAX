"""Serialize project writers and define the free-space reserve for the runtime."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path

RESERVE_BYTES = 20 * 1024**3
LOCK = Path(os.environ.get('ASB_WRITER_LOCK', str(Path(__file__).resolve().parents[1]/'.artifacts/platform-disk-writer.lock')))


@contextmanager
def writer_lock(*, inherited_fd=None):
    if inherited_fd is not None:
        # Coordinated children share the parent's locked open file description.
        # The global exclusion remains held throughout their combined lifetime.
        actual=os.fstat(inherited_fd);expected=LOCK.stat()
        if (actual.st_dev,actual.st_ino)!=(expected.st_dev,expected.st_ino):
            raise ValueError('inherited writer descriptor is not the project lock')
        fcntl.flock(inherited_fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield inherited_fd
        return
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield stream.fileno()
