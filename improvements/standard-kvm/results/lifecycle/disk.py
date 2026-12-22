"""Whole-device issue/completion samples from tests/cold_disk.py.

Counts, bytes, queue time and service statistics use issue in [begin, end).
Coverage clips all overlapping service intervals, including earlier issues.
The legacy list in disk.json[1] contains summaries, not parser counters.
"""
import json
from pathlib import Path
import re


NS_PER_MS = 1_000_000
MISSES = ('missing_insert', 'repeated_issue', 'no_issue', 'unfinished')


def _read_trace(path):
    header, counters, requests = json.loads(path.read_text())
    match = re.search(r'entries-in-buffer/entries-written:\s*(\d+)/(\d+)', header)
    if not match or int(match[1]) != int(match[2]) or not requests:
        raise ValueError('lost or missing block events')
    audited = isinstance(counters, dict)
    if audited:
        if ('unfinished' not in counters or set(counters) - set(MISSES)
                or any(type(n) is not int or n < 0 for n in counters.values())):
            raise ValueError('bad block parser counters')
    elif not isinstance(counters, list):
        raise ValueError('unknown disk receipt format')
    audit = dict(trace_events=int(match[1]), parse_audited=audited)
    for name in MISSES:
        audit[name] = counters.get(name, 0) if audited else None
    data = []
    for start, kind, size, queue, service in requests:
        if min(size, queue, service) < 0:
            raise ValueError('negative block request size or duration')
        data.append((round(start * NS_PER_MS), kind, size,
                     round(queue * NS_PER_MS), round(service * NS_PER_MS)))
    # trace_rows appends in completion order. Concurrent reads can finish out of order.
    return audit, sorted(data)


def _windows(result, cold):
    if (result['status'] != 'PASS' or cold['status'] != 'PASS'
            or result['run_id'] != cold['run_id'] or cold['resident_bytes'] != 0):
        raise ValueError('unverified cold start')
    origin = result['rollout_start_monotonic_ns']
    yield 'zero_residency', cold['started_ns'] - origin, cold['checked_ns'] - origin, 0
    start, = (e for e in result['events'] if e['kind'] == 'START')
    writer, = (e for e in result['events'] if e['kind'] == 'FORK' and e['branch_id'] == 'writer')
    yield 'START', start['start_ns'], start['end_ns'], 0
    yield 'writer_FORK', writer['start_ns'], writer['end_ns'], 0

    # CommandBackend.create records durations, without absolute command stamps.
    # Assign the unmeasured remainder after the commands and report the maximum shift.
    life, = (r for r in result['lifecycle'] if r['operation'] == 'start'
             and r['sandbox_id'] == start['sandbox_id'])
    phases = life['start_phases_ns']
    now = start['start_ns'] + life['start_request_ns']
    slack = start['end_ns'] - now - life['start_prepare_ns']
    if slack < 0 or sum(phases.values()) != life['start_prepare_ns']:
        raise ValueError('inconsistent START phases')
    for key in ('offline', 'uname', 'mkdir', 'uploads', 'files', 'bootstrap_1'):
        end = now + phases[key]
        if key in ('uname', 'mkdir', 'bootstrap_1'):
            yield key, now, end, slack
        now = end


def _coverage(reads, begin, end, threshold=0):
    cursor, total = begin, 0
    for issue, _, _, _, service in reads:
        if service > threshold:
            stop = min(issue + service, end)
            total += max(0, stop - max(issue, cursor))
            cursor = max(cursor, stop)
    return total / NS_PER_MS


def summarize(folder: Path) -> list[dict]:
    """Return the three measured windows and their three nested START estimates."""
    folder = Path(folder)
    result = json.loads((folder / 'result.json').read_text())
    cold = json.loads((folder / 'pre-run-backing-residency.json').read_text())
    audit, data = _read_trace(folder / 'disk.json')
    reads = [r for r in data if r[1] == 'R']
    rows = []
    for stage, begin, end, slack in _windows(result, cold):
        if begin >= end:
            raise ValueError('empty disk window')
        rd = [r for r in reads if begin <= r[0] < end]
        wr = [r for r in data if r[1] == 'W' and begin <= r[0] < end]
        times = sorted(r[4] for r in rd)
        # Nearest-rank p95. An empty window has no percentile.
        p95 = times[(95 * len(rd) - 1) // 100] / NS_PER_MS if rd else None
        rows.append(dict(stage=stage, elapsed_ms=(end - begin) / NS_PER_MS,
                         alignment_slack_ms=slack / NS_PER_MS, reads=len(rd), writes=len(wr),
                         read_B=sum(r[2] for r in rd), write_B=sum(r[2] for r in wr),
                         read_service_ms=sum(times) / NS_PER_MS,
                         read_queue_ms=sum(r[3] for r in rd) / NS_PER_MS,
                         read_union_ms=_coverage(reads, begin, end),
                         read_gt5_count=sum(t > 5 * NS_PER_MS for t in times),
                         read_gt5_union_ms=_coverage(reads, begin, end, 5 * NS_PER_MS),
                         read_p95_ms=p95, **audit))
    return rows
