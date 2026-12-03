"""Reconcile stored syscall counters against the complete compressed trace."""
import gzip
import re

NAMES = 'read|pread64|readv|preadv|preadv2|write|pwrite64|writev|pwritev|pwritev2|fsync|fdatasync'
START = re.compile(r'(' + NAMES + r')\(')
LINE = re.compile(r'\s*(\d+)\s+\d+\.\d+\s+(.*)')
CALL = re.compile(r'(\w+)\((-?\d+)(?:<(.+?)>)?(\(deleted\))?(?:,.*)?\)\s+=\s+(-?\d+).*<([\d.]+)>$')


def reconcile(path, stored):
    result = dict(stored)
    pending = {}
    regular_paths = set()
    calls = recovered = 0
    with gzip.open(path, 'rt') as stream:
        for line in stream:
            match = LINE.match(line)
            if not match:
                continue
            pid, call = match.groups()
            if START.match(call):
                calls += 1
            if '<unfinished ...>' in call:
                assert pid not in pending, (path, line)
                pending[pid] = call.split('<unfinished ...>')[0]
                continue
            resumed = re.match(r'<\.\.\. (\w+) resumed>(.*)', call)
            if resumed:
                call = pending.pop(pid) + resumed[2]
            if not START.match(call):
                continue
            match = CALL.fullmatch(call)
            if not match:
                raise ValueError(f'unparsed syscall in {path}: {call}')
            name, fd, filename, deleted, returned, duration = match.groups()
            returned = int(returned)
            kind = 'read' if name.startswith(('read', 'pread')) else 'write' if name.startswith(('write', 'pwrite')) else name
            if kind in ('read', 'write') and returned >= 0 and filename and filename.startswith('/') and '<' not in filename:
                regular_paths.add(filename)
            # The original guest parser omitted the external (deleted) marker.
            # Version 2 handles it directly; preserve stored raw observations.
            if stored.get('trace_format_version', 1) >= 2 or not deleted:
                continue
            recovered += 1
            if returned < 0:
                result['failed_calls'] += 1
                continue
            if not filename or not filename.startswith('/') or '<' in filename:
                result['excluded_calls'] += 1
                continue
            # These are open, unlinked regular files. -yy annotates devices;
            # pipes and sockets have non-path descriptors. proc/sys files
            # cannot be unlinked by these workloads.
            if kind in ('fsync', 'fdatasync') and filename not in regular_paths:
                result['unclassified_calls'] += 1
                result['unclassified_paths'] = sorted(set(result['unclassified_paths']) | {filename})
                continue
            result[kind+'_calls'] += 1
            result[kind+'_ns'] += round(float(duration)*1e9)
            if kind in ('read', 'write'):
                result['logical_'+kind+'_bytes'] += returned
                result['transient_file_calls'] += 1
    assert not pending, (path, pending)
    counted = sum(result[k] for k in ['read_calls','write_calls','fsync_calls','fdatasync_calls',
        'failed_calls','excluded_calls','unclassified_calls'])
    assert calls == counted, (path, calls, counted)
    result['trace_calls'] = calls
    result['recovered_deleted_calls'] = recovered
    return result
