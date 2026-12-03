"""Summarize ordinary-file syscalls from an independent strace replay."""
import os
from pathlib import Path
import re
import stat

READS = {'read', 'pread64', 'readv', 'preadv', 'preadv2'}
WRITES = {'write', 'pwrite64', 'writev', 'pwritev', 'pwritev2'}
SYNCS = {'fsync', 'fdatasync'}


def summarize(text, root):
    totals = {key: 0 for key in ('logical_read_bytes', 'logical_write_bytes', 'read_calls',
        'write_calls', 'read_ns', 'write_ns', 'fsync_calls', 'fdatasync_calls', 'fsync_ns',
        'fdatasync_ns', 'failed_calls', 'unclassified_calls', 'excluded_calls', 'transient_file_calls')}
    pending = {}
    unknown = set()
    regular_paths = set()
    for line in text.splitlines():
        match = re.match(r'\s*(\d+)\s+\d+\.\d+\s+(.*)', line)
        if not match:
            continue
        pid, call = match.groups()
        if '<unfinished ...>' in call:
            pending[pid] = call.split('<unfinished ...>')[0]
            continue
        resumed = re.match(r'<\.\.\. (\w+) resumed>(.*)', call)
        if resumed:
            prefix = pending.pop(pid, '')
            if not prefix:
                raise ValueError('unmatched resumed syscall: '+line)
            call = prefix + resumed[2]
        match = re.match(r'(\w+)\((-?\d+)(?:<(.+?)>)?(?:\(deleted\))?,.*\)\s+=\s+(-?\d+).*<([\d.]+)>$', call)
        if not match:
            # fsync/fdatasync have no comma after their single fd argument.
            match = re.match(r'(\w+)\((-?\d+)(?:<(.+?)>)?(?:\(deleted\))?\)\s+=\s+(-?\d+).*<([\d.]+)>$', call)
        if not match or match[1] not in READS | WRITES | SYNCS:
            continue
        name, fd, filename, returned, duration = match.groups()
        returned = int(returned)
        if returned < 0:
            totals['failed_calls'] += 1
            continue
        relative = filename[len(str(root)):] if filename and filename.startswith(str(root)+'/') else filename
        if (not filename or not filename.startswith('/') or '<' in filename or
                relative.startswith(('/proc/', '/sys/'))):
            totals['excluded_calls'] += 1
            continue
        filename = filename.removesuffix(' (deleted)')
        candidates = [Path(filename), Path(root)/filename.lstrip('/')]
        existing = next((p for p in candidates if p.exists()), None)
        if existing is not None:
            if not stat.S_ISREG(existing.stat().st_mode):
                totals['excluded_calls'] += 1
                continue
        elif name in READS | WRITES:
            # Successful byte I/O on a decoded pathname excludes directories;
            # -yy identifies pipes, sockets, character and block devices above.
            # This includes temporary files renamed/unlinked before tool exit.
            totals['transient_file_calls'] += 1
        elif filename in regular_paths:
            pass
        else:
            totals['unclassified_calls'] += 1
            unknown.add(filename)
            continue
        regular_paths.add(filename)
        kind = 'read' if name in READS else 'write' if name in WRITES else name
        totals[kind+'_calls'] += 1
        totals[kind+'_ns'] += round(float(duration)*1e9)
        if name in READS | WRITES:
            totals['logical_'+kind+'_bytes'] += returned
    totals['unclassified_paths'] = sorted(unknown)
    totals['unfinished_calls'] = len(pending)
    totals['trace_format_version'] = 2
    return totals


def block_counters(root):
    device = os.stat(root).st_dev
    path = Path('/sys/dev/block')/f'{os.major(device)}:{os.minor(device)}'/'stat'
    values = list(map(int, path.read_text().split()))
    return dict(read_requests=values[0], read_bytes=values[2]*512,
                write_requests=values[4], write_bytes=values[6]*512)
