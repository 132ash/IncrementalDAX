"""One-shot file-cache intervention inside an owned diagnostic guest only."""
import argparse
import json
import os
from pathlib import Path
import time

from guest_diskstats import parse
from kernel_cache_metadata import decode_header


def snapshot(proc_root=Path('/proc'), sys_root=Path('/sys'), *, require_page_events=False):
    started = time.monotonic_ns()
    # This diagnostic-kernel interface is also the guard against host use.
    proc_root, sys_root = Path(proc_root), Path(sys_root)
    diagnostic = proc_root/'asb_pagecache'
    if require_page_events and not diagnostic.exists():
        raise RuntimeError('per-page events require /proc/asb_pagecache')
    header = decode_header(diagnostic.read_bytes()) if diagnostic.exists() else None
    memory = {v[0].rstrip(':'): int(v[1]) for line in (proc_root/'meminfo').read_text().splitlines()
              if len(v := line.split()) == 3 and v[2] == 'kB'}
    vmstat = dict(line.split() for line in (proc_root/'vmstat').read_text().splitlines())
    result = dict(start_monotonic_ns=started,
                timestamp_ns=time.time_ns(), kernel=os.uname().release,
                boot_id=(proc_root/'sys/kernel/random/boot_id').read_text().strip(),
                cache_source='asb_pagecache' if header else 'meminfo_fallback',
                metadata=header, guest_cache_bytes=header['records'] * header['page_size'] if header else memory['Cached']*1024,
                meminfo_kib=memory,
                vmstat={k: int(vmstat[k]) for k in ('pgfault', 'pgmajfault', 'pgpgin', 'pgpgout')},
                disks=parse((proc_root/'diskstats').read_text()))
    result['disk_is_partition'] = {name: (sys_root/'class/block' / name / 'partition').exists()
                                   for name in result['disks']}
    result['end_monotonic_ns'] = time.monotonic_ns()
    return result


def control(policy):
    assert policy in ('preserve', 'drop-clean', 'observe')
    before = snapshot()
    if policy == 'observe':
        return dict(status='PASS', policy=policy, observation=before)
    if before['cache_source'] != 'asb_pagecache':
        product = Path('/sys/class/dmi/id/product_name')
        if not product.exists() or 'Firecracker' not in product.read_text():
            raise RuntimeError('cache intervention requires an owned Firecracker guest')
    begin = time.monotonic_ns()
    os.sync()
    sync_ns = time.monotonic_ns() - begin
    synced = snapshot()
    begin = time.monotonic_ns()
    if policy == 'drop-clean':
        Path('/proc/sys/vm/drop_caches').write_text('1\n')
    control_ns = time.monotonic_ns() - begin
    after = snapshot()
    assert before['boot_id'] == synced['boot_id'] == after['boot_id']
    return dict(status='PASS', policy=policy, before_sync=before, after_sync=synced,
                after_control=after, sync_ns=sync_ns, control_ns=control_ns,
                guest_cache_reduction_bytes=synced['guest_cache_bytes'] - after['guest_cache_bytes'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('policy', choices=('preserve', 'drop-clean', 'observe'))
    args = parser.parse_args()
    print(json.dumps(control(args.policy)))
