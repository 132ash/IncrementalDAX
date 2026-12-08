#!/usr/bin/env python3
"""Small-file read reuse and immutable source-slice locality from existing traces.

Only successful nonempty reads of files in the offline manifest are classified.
Sizes/source locations describe that base image; generated files remain unknown.
This is an offline diagnostic, never part of startup or checkpoint.
"""
import argparse
from collections import Counter, defaultdict, OrderedDict
import gzip
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'linux/qemu'), str(ROOT/'benchmarks/support')]
from prepared_catalog import HEADER, PreparedCatalog, PreparedRecords


def analyze(trace_root, offline):
    manifest = json.loads((offline/'base-manifest.json').read_text())['files']
    files = {r['file']: r for r in manifest}
    artifact = offline/'base-0-tail-full-page.prepared'
    with artifact.open('rb') as stream:
        header = HEADER.unpack(stream.read(HEADER.size))
        meta = json.loads(stream.read(header[3]))
    base = PreparedCatalog(artifact, meta['policy'], meta['image_bytes'])
    records = PreparedRecords(base, [(i, 1, 0) for i in range(len(meta['windows']))])
    slices = {}
    for path, row in files.items():
        if not 4096 <= row['size'] < 512 << 10:
            continue
        resolved = records.get(row['ino'])
        if not resolved or len(resolved['extents']) != 1:
            continue
        e = resolved['extents'][0]
        if e['logical'] == 0 and e['length'] >= row['size'] and e['offset']//(2 << 20) == (e['offset']+row['size']-1)//(2 << 20):
            slices[path] = (meta['windows'][e['binding']][0], e['offset']//(2 << 20))
    base.close()
    totals = Counter()
    buckets = defaultdict(Counter)
    events = defaultdict(list)
    for path in sorted(trace_root.glob('*-idax-*-io.txt.gz')):
        role = re.search(r'-idax-(backbone|early_\d+|late_\d+)-', path.name)[1]
        pending = {}
        with gzip.open(path, 'rt') as stream:
            for line in stream:
                match = re.match(r'\s*(\d+)\s+(\d+\.\d+)\s+(.*)', line)
                if not match:
                    continue
                pid, stamp, call = match.groups()
                if '<unfinished ...>' in call:
                    pending[pid] = (stamp, call.split('<unfinished ...>')[0]); continue
                resumed = re.match(r'<\.\.\. \w+ resumed>(.*)', call)
                if resumed:
                    old = pending.pop(pid, None)
                    if old is None:
                        continue
                    stamp, prefix = old; call = prefix + resumed[1]
                read = re.match(r'(?:read|pread64|readv|preadv|preadv2)\(\d+<(.+?)>.*\)\s+=\s+(\d+)\b', call)
                if not read or not int(read[2]):
                    continue
                filename, size = read[1], int(read[2])
                if not filename.startswith('/') or filename.startswith(('/proc/', '/sys/', '/dev/')):
                    continue
                filename = filename.removeprefix('/mnt/native-checkpoint/').lstrip('/')
                totals['read_calls'] += 1; totals['read_bytes'] += size
                row = files.get(filename)
                if row is None:
                    totals['unknown_calls'] += 1; continue
                bucket = 'below_4k' if row['size'] < 4096 else '4k_to_512k' if row['size'] < 512 << 10 else 'at_least_512k'
                buckets[bucket]['calls'] += 1; buckets[bucket]['bytes'] += size
                if row['size'] < 512 << 10:
                    events[role].append((float(stamp), filename, path.name))
    repeated = across_actions = small = neighboring = same_slice = cached = eligible = 0
    for rows in events.values():
        seen = {}; lru = OrderedDict(); previous = None
        for _, filename, action in sorted(rows):
            small += 1
            repeated += filename in seen
            across_actions += filename in seen and seen[filename] != action
            seen.setdefault(filename, action)
            section = slices.get(filename)
            if section is None:
                continue
            eligible += 1
            cached += section in lru
            lru[section] = True; lru.move_to_end(section)
            if len(lru) > 4:
                lru.popitem(last=False)
            if previous and previous[0] != filename:
                neighboring += 1; same_slice += previous[1] == section
            previous = filename, section
    return dict(trace_root=str(trace_root), buckets=dict(buckets), **totals,
        small_read_calls=small, repeated_read_calls=repeated, repeated_across_action_calls=across_actions,
        single_slice_read_calls=eligible, four_slot_hits=cached,
        adjacent_distinct_files=neighboring, adjacent_same_slice=same_slice,
        scope='base-manifest files; positive reads; exact source slices only for wholly covered single-slice files')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trace-root', type=Path, required=True)
    parser.add_argument('--offline', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(analyze(args.trace_root, args.offline), indent=2)+'\n')


if __name__ == '__main__':
    main()
