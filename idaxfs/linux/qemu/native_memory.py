"""QEMU RAM/device snapshots with externally restored immutable IDAX bindings."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import time


def wait_migration(qmp, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        result = qmp.execute('query-migrate')
        if result.get('status') == 'completed':
            return result
        if result.get('status') in ('failed', 'cancelled'):
            raise RuntimeError(result)
        if time.monotonic() > deadline:
            raise TimeoutError(result)
        time.sleep(.02)


def save_memory(guest, directory, backing):
    """The guest has frozen data and unmounted the host tooling export."""
    directory.mkdir()
    qmp = guest.vm.qmp
    bindings = qmp.execute('x-query-idax') if guest.vm.manager else []
    paths = {}
    for path in backing:
        path = Path(path)
        st = path.stat()
        paths[(st.st_dev, st.st_ino)] = path
    for row in bindings:
        if row['writable'] or row['pool'] or row['prepared']:
            raise ValueError('native memory snapshot requires immutable bindings')
        row['path'] = str(paths[(row['device'], row['inode'])])
    start = time.perf_counter_ns()
    qmp.execute('migrate-set-parameters', {'max-bandwidth': 16 << 30})
    path = directory/'ram.state'
    qmp.execute('migrate', {'uri': 'exec:cat > ' + shlex.quote(str(path))})
    state = wait_migration(qmp)
    with path.open('rb') as stream:
        os.fsync(stream.fileno())
    result = dict(bindings=bindings, ram=str(path), save_ns=time.perf_counter_ns()-start,
        migration=state, snapshot_bytes=path.stat().st_size)
    with (directory/'memory.json').open('w') as stream:
        json.dump(result,stream,indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(directory,os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return result


def restore_memory(guest, record):
    qmp = guest.vm.qmp
    start = time.perf_counter_ns()
    for b in record['bindings']:
        with open(b['path'], 'rb') as stream:
            st = os.fstat(stream.fileno())
            if (st.st_dev, st.st_ino) != (b['device'], b['inode']) or st.st_mode & 0o222:
                raise ValueError('immutable source identity changed')
            fcntl.flock(stream, fcntl.LOCK_SH)
            qmp.execute('getfd', {'fdname': 'native-source'}, stream.fileno())
            qmp.execute('getfd', {'fdname': 'native-lease'}, stream.fileno())
            qmp.execute('x-idax-bind', {k: b[k] for k in ('index','generation','layer','offset','length','file-offset')} |
                {'fdname': 'native-source', 'lease-fdname': 'native-lease'})
    bound = time.perf_counter_ns()
    qmp.execute('migrate-incoming', {'uri': 'exec:cat ' + shlex.quote(record['ram'])})
    state = wait_migration(qmp)
    if qmp.execute('query-status')['status'] != 'running':
        qmp.execute('cont')
    return dict(binding_ns=bound-start, restore_ns=time.perf_counter_ns()-bound, migration=state)
