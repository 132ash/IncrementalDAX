"""Run the shared causal scheduler as an unprivileged KVM user."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import sys

from evaluation.branching.audit import _decisions
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS, audit_tree
from evaluation.rollout.events import check, load_campaign
from evaluation.rollout.matrix import campaign_workload
from evaluation.rollout.replay import Replay, physical_events
from evaluation.rollout.replay.parent import audit_replacements
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.shale.src.backend import Backend
from evaluation.shale.src.build import KERNEL

MODES = ('shale-seal', 'shale-blk')


class PhysicalReplay(Replay):
    """Concurrent restores can finish in a different order from allocation."""
    async def allocate(self, key, snapshot=None):
        await super().allocate(key, snapshot)
        self.vm_ids[key] = self.vms[key]


def audit(campaign, result):
    meta, events = campaign
    r = result
    check(meta['source'] == 'live_llm' and meta['network'] == 'offline'
          and meta['events_sha256'] == r['events_sha256']
          and r['status'] == 'PASS' and r['replay_equivalent'] and not r['cleanup_errors']
          and r['parent_policy'] == 'restore' and r['timing']['wait_actual_ns'] == 0
          and r['expected_rollouts'] == r['completed_rollouts'] == r['verified_rollouts']
          and r['planned_tools'] == r['returned_tools']
          and all(e['event_id'] == row['event_id'] and e['kind'] == row['kind']
                  and e['branch_id'] == row['branch_id'] and row['status'] == 'PASS'
                  and (row['kind'] != 'TOOL' or row['execution_match'])
                  for e, row in zip(events, r['events'], strict=True)), 'incomplete or divergent replay')
    audit_replacements(r, meta['strategy'])
    by_id = {row['event_id']:row for row in r['events']}
    check(all(0 <= row['start_ns'] <= row['end_ns'] <= r['elapsed_ns']
              and row['end_ns'] - row['start_ns'] == row['elapsed_ns']
              and all(by_id[dep]['end_ns'] <= row['start_ns'] for dep in e['after'])
              for e, row in zip(events, r['events'], strict=True)), 'dependency or timing mismatch')
    if meta['strategy'] == 'oracle-tvcache':
        audit_tree(meta['offline_prefix'], r['events'])
    vms = r['vms']
    births = {e['sandbox_id']: e for e in physical_events(r['events']) if e['kind'] in ('START', 'FORK')}
    check(vms.keys() == births.keys(), 'missing VM')
    for sid, rec in vms.items():
        check(rec['start_ns'] < rec['executable_ns'] < rec['exit_ns'] and rec['storage']
              and births[sid].get('snapshot_id') == rec['parent'], 'VM lifecycle mismatch')
        if rec['parent']:
            parent = vms[rec['parent']]
            check(parent['index_ready_ns'] <= rec['start_ns'] < rec['exit_ns'] <= parent['release_ns']
                  and rec['parent_ram_inode'] == parent['ram_inode']
                  and rec['upper_inode'] != parent['upper_inode'], 'restore mismatch')
    for e in r['events']:
        if e['kind'] == 'SNAPSHOT':
            rec = vms[e['sandbox_id']]
            check(e['checkpoint_pause_requested_ns'] == CHECKPOINT_PAUSE_NS <= e['checkpoint_pause_ns']
                  and rec['executable_ns'] <= rec['snapshot_begin_ns'] < rec['snapshot_end_ns']
                  <= rec['exit_ns'] <= rec['index_ready_ns'] and rec['remaining_ms'] >= 0, 'invalid save')
    return _decisions(events, r['events'])


def join_and_drop(group):
    """Join the caller's fresh cgroup, then discard privileges before launching anything."""
    check(group.parent == Path('/sys/fs/cgroup') and re.fullmatch(r'shale-[0-9a-f]{32}', group.name)
          and not (group / 'cgroup.procs').read_text().strip(), 'requires an empty dedicated cgroup')
    (group / 'cgroup.procs').write_text(str(os.getpid()))
    uid, gid = int(os.environ['SUDO_UID']), int(os.environ['SUDO_GID'])
    check(uid != 0, 'requires ordinary user')
    os.initgroups(pwd.getpwuid(uid).pw_name, gid)
    os.setgid(gid)
    os.setuid(uid)


def archive(out, destination):
    """Keep the transport, raw per-VM and monitor evidence without transient images."""
    for pattern in ('*.json', 'vm-*/*.txt', 'vm-*/*.json', 'vm-*/console.log', 'monitor/*.json*'):
        for path in out.glob(pattern):
            target = destination / path.relative_to(out)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def zero_and_monitor(args):
    load_asb_runtime()
    from host_sandbox_monitor import CgroupMonitor, CgroupDirectBinding
    from prepared_image_cache import identity
    from zero_residency import _pin_and_evict
    binding = CgroupDirectBinding(args.cgroup, args.out, service_pid=os.getpid())
    check(Path('/sys/kernel/mm/ksm/run').read_text().strip() == '0', 'KSM is active')
    files = [dict(path=str(p.resolve()), aliases=[], **identity(p)) for p in (
        KERNEL, args.out / 'initrd', args.image / 'base.raw', args.image / 'base/index.bin',
        args.image / 'base/layers.json')]
    _pin_and_evict(files)
    (args.out / 'residency.json').write_text(json.dumps(files, indent=2))
    check(sum(row['resident_bytes'] for row in files) == 0, 'nonzero backing residency')
    return CgroupMonitor(binding, args.out / 'monitor')


async def run(args):
    check(bool(args.cgroup) != bool(args.campaign), 'supply either a diagnostic graph or a measured cgroup')
    campaign = load_campaign(args.campaign) if args.campaign else json.load(sys.stdin)
    workload = campaign_workload(campaign[0])
    args.out.mkdir(mode=0o700)
    backend = Backend(args.out, args.image, workload, args.mode == 'shale-seal')
    engine = PhysicalReplay(backend, campaign, verify=True, wait='zero', parent_policy='restore',
                            checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)
    monitor = zero_and_monitor(args) if args.cgroup else None
    backend.monitor = monitor
    result = dict(status='FAIL')
    try:
        result = await engine.run(workload)
    finally:
        for sid in list(backend.live):
            await backend.delete(sid)
        if monitor:
            metrics = monitor.stop()
            metrics['host_monitor_samples'] = metrics.pop('samples')
            result.update(rollout_start_monotonic_ns=engine.origin, **metrics)
        result.update(vms=backend.records, image=backend.base, machine=backend.cfg, prototype=args.mode,
                      kind='replay' if args.cgroup else 'correctness-only')
        (args.out / 'result.json').write_text(json.dumps(result, indent=2))
        # All VM processes are gone. Only remove our own disposable layers.
        for sid in backend.records:
            folder = args.out / sid
            for name in ('upper.raw', 'state', 'memory', 'private.bin'):
                (folder / name).unlink(missing_ok=True)
            if (folder / 'index').is_dir():
                shutil.rmtree(folder / 'index')
    print(result['status'], str(result.get('first_difference') or '')[:600], flush=True)
    print(audit(campaign, result), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=MODES, required=True)
    parser.add_argument('--image', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--campaign', type=Path)
    parser.add_argument('--cgroup', type=Path)
    parser.add_argument('--archive', type=Path)
    args = parser.parse_args()
    if args.cgroup:
        join_and_drop(args.cgroup)
    check(os.getuid(), 'run as an ordinary user')
    try:
        asyncio.run(run(args))
    finally:
        if args.archive:
            archive(args.out, args.archive)
