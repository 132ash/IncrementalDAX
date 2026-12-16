"""Check cgroup entry, privilege drop, cold backing and host measurement on owned temporary files."""
import argparse
import asyncio
import os
from pathlib import Path
import tempfile
import time

from evaluation.ablation.audit import _audit_monitor
from evaluation.rollout.events import check
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.shale.src.worker import join_and_drop
from evaluation.shale.tests.run import dedicated_group, invoke


def probe(group):
    join_and_drop(group)
    load_asb_runtime()
    from host_sandbox_monitor import CgroupDirectBinding, CgroupMonitor
    from prepared_image_cache import identity
    from zero_residency import _pin_and_evict
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        test = base / 'cold'
        test.write_bytes(b'x' * (1 << 20))
        record = dict(path=str(test), aliases=[], **identity(test))
        _pin_and_evict([record])
        check(not record['resident_bytes'], 'failed private eviction')
        monitor = CgroupMonitor(CgroupDirectBinding(group, base, service_pid=os.getpid()), base / 'monitor')
        started = time.monotonic_ns()
        try:
            with (base / 'sink').open('xb') as f:
                f.write(test.read_bytes())
                f.flush()
                os.fsync(f.fileno())
            time.sleep(.4)
            elapsed = time.monotonic_ns() - started
        finally:
            result = monitor.stop()
        result.update(host_monitor_samples=result.pop('samples'), rollout_start_monotonic_ns=started,
                      elapsed_ns=elapsed)
        _audit_monitor(base, result, record['checked_ns'])
        print('PASS', len(os.getgroups()), 'groups, uid', os.getuid(), 'samples', result['host_monitor_samples'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cgroup', type=Path)
    args = parser.parse_args()
    if args.cgroup:
        probe(args.cgroup)
    else:
        with dedicated_group() as group:
            asyncio.run(invoke(load_asb_runtime(), 'evaluation.shale.tests.check_monitor',
                               ['--cgroup', group], (Path('/tmp'),)))
        check(not group.exists(), 'cgroup cleanup failed')
