"""Read-only BPO comparison of guest reclaim, root device reads and group file mappings."""
from bisect import bisect_left

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import blocks

MIB = 1 << 20


def mapped_growth(stamps, mapped, event):
    lo = bisect_left(stamps, event['start_ns'])
    hi = bisect_left(stamps, event['end_ns'])
    return mapped[hi-1]-mapped[lo] if hi-lo >= 2 else None


def counters(events, expected=5):
    """Forked VMs can inherit counts. Preserve terminal maxima without summing ancestors."""
    values = {}
    for e in events:
        if e['kind'] != 'VERIFY':
            continue
        guest = e['guest_capabilities']
        number = guest['damon_counters']['bytes_reclaimed_regions']
        check(guest['damon_enabled'] == 'Y' and guest['kdamond_pid'] > 0 and type(number) is int and number >= 0
              and guest['damon_actual'] == guest['damon_expected'] and e['branch_id'] not in values,
              'missing or repeated guest counter')
        values[e['branch_id']] = number
    check(len(values) == expected, 'missing terminal measurement')
    return values


def summarize(base, graph, row, cap, result, series):
    """Reuse the result and monitor samples from the accepted cost measurement."""
    r = result
    stamps = [s['monotonic_ns']-r['rollout_start_monotonic_ns'] for s in series]
    mapped = [s['memory_stat']['file_mapped'] for s in series]
    tools = {(e['branch_id'], e['index']): e for e in r['events'] if e['kind'] == 'TOOL'}
    check(len(tools) == row['calls'], 'duplicate tool measurement')
    reads = {k: blocks(e, 'read') for k, e in tools.items()}
    check(abs(sum(reads.values())/MIB-float(row['tool_root_read_mib'])) < 1e-5, 'root read mismatch')
    changes = {k: delta for k, e in tools.items() if (delta := mapped_growth(stamps, mapped, e)) is not None}
    endpoint = counters(r['events'], row['ends'])
    last = max(endpoint, key=endpoint.get)
    top, rise = max(reads, key=reads.get), max(changes, key=changes.get)
    return dict(task=graph['task'], batch=base.name.split('-')[-1], variant=row['variant'], cap_gib=cap,
                cap_hits=row['cap_hits'], peak_gib=row['peak_gib'], seconds=row['seconds'], gib_s=row['gib_s'],
                tools=len(tools), tool_read_bytes=sum(reads.values()), top_branch=top[0], top_index=top[1]+1,
                top_read_bytes=reads[top],
                measured_tools=len(changes), rise_branch=rise[0], rise_index=rise[1]+1, mapped_growth=changes[rise],
                terminal_count=len(endpoint), damon_max_branch=last,
                damon_max_bytes=endpoint[last], host_pgscan=r['memory_pressure']['pgscan'])
