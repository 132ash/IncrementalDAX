"""QEMU RAM/device snapshots with externally restored immutable IDAX bindings."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import time


def merge_ranges(rows):
    """Union identical-generation aperture ranges, retaining authorization."""
    merged = []
    for row in sorted(rows, key=lambda r: (r['index'], r['generation'], r['offset'])):
        row = dict(row)
        if merged and (merged[-1]['index'],merged[-1]['generation']) == (row['index'],row['generation']) and (
                row['offset'] <= merged[-1]['offset'] + merged[-1]['length']):
            previous = merged[-1]
            previous['length'] = max(previous['offset']+previous['length'],row['offset']+row['length'])-previous['offset']
        else:
            merged.append(row)
    return merged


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
    start = time.perf_counter_ns()
    directory.mkdir()
    qmp = guest.vm.qmp
    bindings = qmp.execute('x-query-idax') if guest.vm.manager else []
    hot = merge_ranges([dict(index=e['binding'], **{k:e[k] for k in ('generation','offset','length')})
        for e in guest.call('hot-ranges')]) if bindings and getattr(guest,'mapping_enabled',True) else []
    hot_ns = time.perf_counter_ns() - start
    paths = {}
    for path in backing:
        path = Path(path)
        st = path.stat()
        paths[(st.st_dev, st.st_ino)] = path
    for row in bindings:
        if row['writable'] or row['pool'] or row['prepared']:
            raise ValueError('native memory snapshot requires immutable bindings')
        row['path'] = str(paths[(row['device'], row['inode'])])
    qmp.execute('migrate-set-parameters', {'max-bandwidth': 16 << 30})
    path = directory/'ram.state'
    qmp.execute('migrate', {'uri': 'exec:cat > ' + shlex.quote(str(path))})
    state = wait_migration(qmp)
    with path.open('rb') as stream:
        os.fsync(stream.fileno())
    result = dict(bindings=bindings, hot_ranges=hot, hot_record_ns=hot_ns,
        hot_record_bytes=len(json.dumps(hot,separators=(',',':')).encode()),
        ram=str(path), save_ns=time.perf_counter_ns()-start,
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
    result['save_ns'] = time.perf_counter_ns()-start
    return result


def restore_memory(guest, record):
    qmp = guest.vm.qmp
    start = time.perf_counter_ns()
    qmp.execute('stop')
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
    loaded = time.perf_counter_ns()
    status = qmp.execute('query-status')['status']
    if status != 'paused':
        raise RuntimeError(f'incoming migration is not paused before hot-range preparation: {status}')
    hot = merge_ranges(record.get('hot_ranges', []))
    prepared = qmp.execute('x-idax-prefault', {'ranges': hot}) if hot else {}
    ready = time.perf_counter_ns()
    qmp.execute('cont')
    return dict(binding_ns=bound-start, load_ns=loaded-bound, prefault_ns=ready-loaded,
        restore_ns=time.perf_counter_ns()-bound, total_ns=time.perf_counter_ns()-start,
        paused_state=status, prepared=prepared, migration=state)
