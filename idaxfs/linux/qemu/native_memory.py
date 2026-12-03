"""QEMU RAM/device snapshots with externally restored immutable IDAX bindings."""
import fcntl
import json
import os
import itertools
from pathlib import Path
import shlex
import struct
import time
from bisect import bisect_right

PREFAULT_HEADER = struct.Struct('<8sII')
PREFAULT_ROW = struct.Struct('<4Q')
PREFAULT_LIMIT = 32768
_prefault_sequence = itertools.count()
F_ADD_SEALS = getattr(fcntl, 'F_ADD_SEALS', 1033)
F_GET_SEALS = getattr(fcntl, 'F_GET_SEALS', 1034)
SEAL_IMMUTABLE = 1 | 2 | 4 | 8


def range_memfd(name):
    if hasattr(os, 'memfd_create'):
        return os.memfd_create(name, os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    import ctypes
    libc=ctypes.CDLL(None,use_errno=True)
    libc.memfd_create.argtypes=[ctypes.c_char_p,ctypes.c_uint]
    libc.memfd_create.restype=ctypes.c_int
    fd=libc.memfd_create(name.encode(),3)
    if fd<0:raise OSError(ctypes.get_errno(),'create sealed range FD')
    return fd


def prefault(guest, ranges, *, source_only=False):
    """Send bounded, sealed range data; QEMU retains the binding validation."""
    started = time.perf_counter_ns()
    if not ranges:
        return {}
    qmp = guest.vm.qmp
    if source_only and (not getattr(guest, 'prefault_fd', False) or
                        getattr(getattr(guest, 'prefault_group', None), 'fd', None) is None):
        raise ValueError('source-only preparation requires a restore group')
    if not getattr(guest, 'prefault_fd', False):
        return qmp.execute('x-idax-prefault', {'ranges': ranges})
    for row in ranges:
        fields = [row[k] for k in ('index', 'generation', 'offset', 'length')]
        if any(type(v) is not int or not 0 <= v < 1 << 64 for v in fields):
            raise ValueError('prefault fields must be unsigned 64-bit integers')
        if not row['length'] or (row['offset'] | row['length']) & 4095 or row['offset'] + row['length'] > 1 << 64:
            raise ValueError('invalid prefault range')
    host = dict(validate_ns=time.perf_counter_ns()-started, encode_ns=0,
                memfd_ns=0, transfer_ns=0, qmp_ns=0, cleanup_ns=0)
    result = dict(bytes=0, ranges=0, calls=0, **{'elapsed-ns': 0})
    for start in range(0, len(ranges), PREFAULT_LIMIT):
        tick = time.perf_counter_ns()
        chunk = ranges[start:start + PREFAULT_LIMIT]
        data = bytearray(PREFAULT_HEADER.size + PREFAULT_ROW.size * len(chunk))
        PREFAULT_HEADER.pack_into(data, 0, b'IDAXPFT1', 1, len(chunk))
        for n, row in enumerate(chunk):
            PREFAULT_ROW.pack_into(data, PREFAULT_HEADER.size + n * PREFAULT_ROW.size,
                                  *(row[k] for k in ('index', 'generation', 'offset', 'length')))
        host['encode_ns'] += time.perf_counter_ns()-tick
        tick = time.perf_counter_ns()
        fd = range_memfd('idax-prefault')
        name = 'idax-prefault-' + str(next(_prefault_sequence))
        transferred = False
        shared_transferred = False
        group = getattr(guest, 'prefault_group', None)
        shared_name = name+'-source'
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if not written:
                    raise OSError('short prefault data write')
                view = view[written:]
            fcntl.fcntl(fd, F_ADD_SEALS, SEAL_IMMUTABLE)
            host['memfd_ns'] += time.perf_counter_ns()-tick
            transferred = True
            tick = time.perf_counter_ns()
            qmp.execute('getfd', {'fdname': name}, fd)
            arguments = {'fdname': name}
            if source_only:arguments['source-only'] = True
            if group is not None and group.fd is not None:
                qmp.execute('getfd', {'fdname': shared_name}, group.fd)
                shared_transferred = True
                arguments['source-fdname'] = shared_name
            host['transfer_ns'] += time.perf_counter_ns()-tick
            tick = time.perf_counter_ns()
            value = qmp.execute('x-idax-prefault-data', arguments)
            host['qmp_ns'] += time.perf_counter_ns()-tick
            transferred = False
            shared_transferred = False
            if value['bytes'] != sum(row['length'] for row in chunk) or value['ranges'] != len(chunk):
                raise RuntimeError('incomplete immutable range preparation')
            for key, count in value.items():
                result[key] = result.get(key, 0) + count
        finally:
            tick = time.perf_counter_ns()
            if transferred:
                try:
                    qmp.execute('closefd', {'fdname': name})
                except Exception:
                    pass  # The consuming command also closes its FD on failure.
            if shared_transferred:
                try:
                    qmp.execute('closefd', {'fdname': shared_name})
                except Exception:
                    pass
            os.close(fd)
            host['cleanup_ns'] += time.perf_counter_ns()-tick
    host['total_ns'] = time.perf_counter_ns()-started
    host['other_ns'] = host['total_ns']-sum(v for k,v in host.items() if k!='total_ns')
    result['host'] = host
    return result


def merge_ranges(rows, gap=0):
    """Merge one binding/generation; optional gaps stay within that binding.

    A 64 KiB gap is used only for restore preparation, while saved heat remains
    exact. QEMU validates the resulting range against the immutable binding.
    """
    merged = []
    for row in sorted(rows, key=lambda r: (r['index'], r['generation'], r['offset'])):
        row = dict(row)
        if merged and (merged[-1]['index'],merged[-1]['generation']) == (row['index'],row['generation']) and (
                row['offset'] <= merged[-1]['offset'] + merged[-1]['length'] + gap):
            previous = merged[-1]
            previous['length'] = max(previous['offset']+previous['length'],row['offset']+row['length'])-previous['offset']
        else:
            merged.append(row)
    return merged


def validate_registration(hot,registration):
    started=time.perf_counter_ns()
    rows=[]
    for begin,end in sorted((r['offset'],r['offset']+r['length']) for r in registration['ranges']):
        if rows and begin<=rows[-1][1]:
            if end>rows[-1][1]:rows[-1]=(rows[-1][0],end)
        else:rows.append((begin,end))
    starts=[r[0] for r in rows]
    sorted_at=time.perf_counter_ns()
    for r in hot:
        index=bisect_right(starts,r['offset'])-1
        if index<0 or r['offset']+r['length']>rows[index][1]:
            raise ValueError('hot source range has no device descriptors')
    return dict(hot_ranges=len(hot),hot_bytes=sum(r['length'] for r in hot),
        registered_bytes=sum(end-begin for begin,end in rows),covered=True,
        arrange_ns=sorted_at-started,compare_ns=time.perf_counter_ns()-sorted_at,
        registration_ranges=len(registration['ranges']),merged_ranges=len(rows))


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


def migrate_file(guest,path,incoming=False):
    qmp=guest.vm.qmp;started=time.perf_counter_ns()
    writeback=None
    transport=getattr(guest,'memory_transport','fd')
    command='migrate-incoming' if incoming else 'migrate'
    if transport=='exec':
        uri='exec:cat '+shlex.quote(str(path)) if incoming else 'exec:cat > '+shlex.quote(str(path))
        qmp.execute(command,{'uri':uri})
        if getattr(guest,'memory_fault',False):
            qmp.execute('migrate_cancel');raise RuntimeError('injected during-memory')
        state=wait_migration(qmp)
        migrated=time.perf_counter_ns()
        if not incoming:
            with path.open('rb') as stream:os.fsync(stream.fileno())
    else:
        with path.open('rb' if incoming else 'xb') as stream:
            submitted=False;worker=None
            try:
                if not incoming and getattr(guest,'memory_writeback',False):
                    from migration_writeback import Writeback
                    worker=Writeback(stream.fileno())
                submitted=True
                qmp.execute('getfd',{'fdname':'idax-memory'},stream.fileno())
                qmp.execute(command,{'uri':'fd:idax-memory'});submitted=False
                if getattr(guest,'memory_fault',False):
                    qmp.execute('migrate_cancel');raise RuntimeError('injected during-memory')
                state=wait_migration(qmp)
                if worker:
                    pending,worker=worker,None
                    writeback=pending.close()
                migrated=time.perf_counter_ns()
                if not incoming:os.fsync(stream.fileno())
            finally:
                if submitted:
                    try:qmp.execute('closefd',{'fdname':'idax-memory'})
                    except Exception:pass
                if worker:worker.close()
    return state,dict(transport=transport,migration_ns=migrated-started,
        ram_sync_ns=time.perf_counter_ns()-migrated if not incoming else 0,writeback=writeback)


def save_memory(guest, directory, backing, hot_ranges=None):
    """The guest has frozen data and unmounted the host tooling export."""
    start = time.perf_counter_ns()
    active=guest.call('catalog-registration') if getattr(guest,'active_descriptors',False) else None
    registration_done=time.perf_counter_ns()
    reporting=guest.call('catalog-report-free')
    reporting_done=time.perf_counter_ns()
    directory.mkdir()
    qmp = guest.vm.qmp
    bindings = qmp.execute('x-query-idax') if guest.vm.manager else []
    binding_done=time.perf_counter_ns()
    hot = merge_ranges([dict(index=e['binding'], **{k:e[k] for k in ('generation','offset','length')})
        for e in guest.call('hot-ranges')]) if hot_ranges is None and bindings and getattr(guest,'mapping_enabled',True) else []
    if hot_ranges is not None:
        hot = merge_ranges([dict(index=e['binding'], **{k:e[k] for k in ('generation','offset','length')}) for e in hot_ranges])
    ranges_done=time.perf_counter_ns()
    validation=validate_registration(hot,active) if active else None
    hot_ns = time.perf_counter_ns() - start
    hot_profile=dict(registration_ns=registration_done-start,reporting_ns=reporting_done-registration_done,
        bindings_ns=binding_done-reporting_done,ranges_ns=ranges_done-binding_done,
        validation_ns=start+hot_ns-ranges_done,validation=validation)
    paths = {}
    block_path=os.environ.get('IDAX_BLOCK_ROOT')
    if block_path:
        root=json.loads(Path(block_path).read_text())
        backing=[*backing,*(r['path'] for kind in ('sources','nodes') for r in root[kind] if r)]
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
    state,transfer=migrate_file(guest,path)
    result = dict(source_policy=getattr(guest,'source_policy',None),active_registration=active,reporting=reporting,bindings=bindings, hot_ranges=hot, hot_record_ns=hot_ns,hot_record_profile=hot_profile,
        hot_record_bytes=len(json.dumps(hot,separators=(',',':')).encode()),
        ram=str(path), save_ns=time.perf_counter_ns()-start,
        migration=state,transfer=transfer,snapshot_bytes=path.stat().st_size)
    encoded=time.perf_counter_ns()
    with (directory/'memory.json').open('w') as stream:
        stream.write(json.dumps(result,separators=(',',':')))
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(directory,os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    result['metadata_save_ns']=time.perf_counter_ns()-encoded
    result['save_ns'] = time.perf_counter_ns()-start
    return result


def restore_memory(guest, record):
    qmp = guest.vm.qmp
    start = time.perf_counter_ns()
    qmp.execute('stop')
    groups = {}
    for b in record['bindings']:
        groups.setdefault((b['device'],b['inode'],b['path']),[]).append(b)
    for (device,inode,path),bindings in groups.items():
        with open(path, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if (st.st_dev, st.st_ino) != (device,inode) or st.st_mode & 0o222:
                raise ValueError('immutable source identity changed')
            fcntl.flock(stream, fcntl.LOCK_SH)
            qmp.execute('getfd', {'fdname': 'native-source'}, stream.fileno())
            qmp.execute('getfd', {'fdname': 'native-lease'}, stream.fileno())
            qmp.execute('x-idax-bind-ranges', dict(layer=bindings[0]['layer'],
                ranges=[{k:b[k] for k in ('index','generation','offset','length','file-offset')} for b in bindings],
                **{'fdname':'native-source','lease-fdname':'native-lease'}))
    policy=record.get('source_policy')
    if policy:
        live={(b['index'],b['generation']) for b in record['bindings']}
        policy=dict(policy,ranges=[r for r in policy['ranges'] if (r['index'],r['generation']) in live])
        qmp.execute('x-idax-source-policy',policy);guest.source_policy=policy
    bound = time.perf_counter_ns()
    state,transfer=migrate_file(guest,Path(record['ram']),incoming=True)
    loaded = time.perf_counter_ns()
    status = qmp.execute('query-status')['status']
    if status != 'paused':
        raise RuntimeError(f'incoming migration is not paused before hot-range preparation: {status}')
    if record['bindings'] and getattr(guest,'mapping_enabled',True):
        qmp.execute('x-idax-register-sources')
    registered = time.perf_counter_ns()
    preparation = getattr(guest, 'prefault_preparation', None)
    if preparation is not None:guest.prefault_group=preparation.result()
    dependency_ready = time.perf_counter_ns()
    group = getattr(guest, 'prefault_group', None)
    hot = (group.ranges if group is not None and hasattr(group, 'ranges') else
           merge_ranges(record.get('hot_ranges', []), gap=64<<10))
    original_bytes = (group.original_bytes if group is not None and hasattr(group, 'original_bytes') else
                      sum(r['length'] for r in merge_ranges(record.get('hot_ranges', []))))
    merged = time.perf_counter_ns()
    prepared = prefault(guest, hot)
    ready = time.perf_counter_ns()
    qmp.execute('cont')
    reset_started=time.perf_counter_ns()
    hints=qmp.execute('x-idax-query-mapping') if getattr(guest,'lightweight_features',{}).get('restore_hints') else None
    policy_reset=(dict(restored_hints=True,ranges=hints['hint-restore-ranges'])
                  if hints and hints['hints-restored'] else
                  guest.call('catalog-policy-reset') if policy else None)
    policy_reset_ns=time.perf_counter_ns()-reset_started
    ended = time.perf_counter_ns()
    return dict(policy_reset=policy_reset,policy_reset_ns=policy_reset_ns,binding_ns=bound-start, load_ns=loaded-bound, source_registration_ns=registered-loaded,prefault_ns=ready-registered,
        prefault_work_started_ns=dependency_ready,prefault_dependency_ns=dependency_ready-registered,
        merge_ns=merged-dependency_ready,cont_ns=reset_started-ready,
        restore_ns=ended-bound, total_ns=ended-start,
        paused_state=status, prepared=prepared, migration=state,transfer=transfer,
        prefault_ranges=hot, prefault_original_ranges=record.get('hot_ranges',[]),
        prefault_sources=[{k:b[k] for k in ('index','generation','device','inode','path','offset','length','file-offset')} for b in record['bindings']],
        prefault_input_ranges=len(hot),prefault_input_bytes=sum(r['length'] for r in hot),
        prefault_extra_bytes=sum(r['length'] for r in hot)-original_bytes)
