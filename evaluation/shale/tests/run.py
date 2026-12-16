"""Read the locked branching inputs and independently run IDAX and the two prototypes."""
import argparse
import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import time
import uuid

from evaluation.branching import matrix
from evaluation.branching.audit import audit_run
from evaluation.branching.cuts import cut_rows as idax_cuts
from evaluation.branching.graphs import CELLS, load_graphs, locked, read
from evaluation.rollout.backends import IDAX, get_profile
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS
from evaluation.rollout.diagnostics import captured_feedback
from evaluation.rollout.events import canonical, check, identity
from evaluation.rollout.matrix import campaign_workload
from evaluation.rollout.replay import Replay
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.shale.src.build import HERE, PROJECT, digest
from evaluation.shale.tests.preflight import check_image, check_storage, preflight

ROOT = HERE.parent
NAME = {'C': 'idax', 'A': 'shale-blk', 'S': 'shale-seal'}
KSM = Path('/sys/kernel/mm/ksm/run')


def private(path):
    path.mkdir(mode=0o700, parents=True)
    os.chown(path, int(os.environ['SUDO_UID']), int(os.environ['SUDO_GID']))


def graphs(source):
    # Avoid even the optional TVCache compiler write in describe().
    for row in read(source / 'selection.json')['graphs']:
        campaign = (source / row['campaign']).resolve(strict=True)
        check(campaign.is_relative_to(source) and row['scenario'] in CELLS, 'invalid frozen graph')
        if row['strategy'] == 'oracle-tvcache':
            check(campaign == source / 'oracle' / Path(row['source']).parents[1].name / 'campaign.json',
                  'oracle compilation missing from source')
    return load_graphs(source)


def selected_case(manifest, name):
    [case] = [c for c in manifest['cases'][name] if c['variant'] == 'C']
    return case


class CaptureReplay(Replay):
    async def milestone(self, label, event):
        if label == 'after_setup_ckpt':
            row = self.rows[event['event_id']]
            root = self.backend.session.output / 'service/snapshot-store/repository/snapshots'
            info = read(root / row['snapshot_id'] / 'idax/idax.json')['metrics']
            row['idax_phases'] = {k: info[k] for k in ('freeze_ns', 'seal_root_ns', 'handoff_ns')}
        await super().milestone(label, event)


def release_idax(result, target, out):
    """Remove only this successful run's private runtime, never its original prepared cache."""
    root = Path(target['runtime_root']) / IDAX
    path = Path(result['runtime'])
    cleanup = result['service_cleanup']
    check(path.resolve(strict=True) == path and path.parent == root and re.fullmatch('[0-9a-f]{16}', path.name)
          and root.parent.name == 'runtime' and root.parent.parent.name.startswith('idax-shale-')
          and path.stat().st_uid == os.getuid() and result['status'] == 'PASS' and cleanup['verified']
          and not cleanup.get('mounts') and not cleanup.get('processes')
          and not any(Path(r.split()[4]).is_relative_to(path)
                      for r in Path('/proc/self/mountinfo').read_text().splitlines()),
          'not a stopped, owned IDAX runtime')
    summary = dict(runtime=str(path), run_id=result['run_id'], cuts=idax_cuts(result))
    locked(out / 'idax-cuts.json', canonical(summary))
    check(read(out / 'idax-cuts.json') == summary, 'failed to archive RAM counters')
    shutil.rmtree(path)


async def idax(runtime, target, manifest, graph, source, campaign, out):
    meta, events = campaign
    case = selected_case(manifest, graph['scenario'])
    feedback = captured_feedback(source / graph['source'], events)

    def engine(backend, monitor):
        return CaptureReplay(backend, campaign, wait='zero', monitor=monitor, verify=True, measure_rewards=True,
                      checkpoint_pause_ns=CHECKPOINT_PAUSE_NS, parent_policy='restore', original_feedback=feedback)

    target = dict(target, scenario=graph['scenario'], sequence=case['sequence'],
                  expected_prepared=manifest['prepared'][meta['task_id']][IDAX])
    result = await runtime.run_case(case, campaign_workload(meta), dict(mode='campaign'), target, out,
                                    engine_factory=engine)
    check(result['status'] == 'PASS', str(result.get('error') or result.get('first_difference'))[:800])
    audit_run(out, case, result, campaign, manifest)
    release_idax(result, target, out)


@contextmanager
def dedicated_group():
    group = Path('/sys/fs/cgroup') / ('shale-' + uuid.uuid4().hex)
    group.mkdir()
    ident = group.stat().st_ino
    try:
        yield group
    finally:
        check(group.stat().st_ino == ident, 'experiment cgroup replaced')
        if (group / 'cgroup.procs').read_text().strip():
            (group / 'cgroup.kill').write_text('1')
            for _ in range(100):
                if not (group / 'cgroup.procs').read_text().strip():
                    break
                time.sleep(.05)
        group.rmdir()


async def invoke(runtime, module, options, watched, *, payload=b''):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-m', module, *map(str, options), stdin=asyncio.subprocess.PIPE,
        cwd=PROJECT, start_new_session=True)
    try:
        await runtime.within_disk_reserve(proc.communicate(payload), watched, module)
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    check(proc.returncode == 0, f'{module} exited with {proc.returncode}')


async def prototype(runtime, manifest, config, work, mode, graph, campaign, out):
    short = graph['scenario'].split('-')[0]
    images = work / 'images'
    if not images.exists():
        private(images)
    image = images / short
    private(out / 'evidence')
    with runtime.writer_lock():
        if not image.exists():
            await invoke(runtime, 'evaluation.shale.src.image',
                         ['--cache', config['image_cache_root'], '--task', short, '--output', image], (work, out))
        basis = check_image(image, short, manifest)
        locked(out / 'base.json', canonical(basis))
        scratch = work / mode / graph['scenario'] / out.name
        private(scratch)
        before = KSM.read_text()
        with dedicated_group() as group, runtime.ksm_lease(get_profile(IDAX, fair=True)):
            during = KSM.read_text()
            check(during.strip() == '0', 'KSM is active')
            await invoke(runtime, 'evaluation.shale.src.worker', [
                '--mode', mode, '--image', image, '--out', scratch / 'vm',
                '--cgroup', group, '--archive', out / 'evidence'], (work, out), payload=canonical(campaign))
        check(before == KSM.read_text() and not group.exists(), 'host state not restored')
        locked(out / 'cleanup.json', canonical(dict(ksm_before=before.strip(), ksm_active=during.strip(),
                                                     restored=True, cgroup=str(group), released=True)))
        check(read(out / 'evidence/result.json') == read(scratch / 'vm/result.json'), 'incomplete archive')
        shutil.rmtree(scratch)


async def main(args):
    from evaluation.shale.tests.report import audit_attempt, publish
    check(re.fullmatch('[a-z][a-z0-9-]{0,32}', args.batch) and args.batch != 'build', 'invalid batch name')
    source = args.source.resolve(strict=True)
    root = ROOT / '.artifacts' / args.batch
    plan, campaigns = graphs(source)
    runtime = load_asb_runtime()
    if args.stage == 'report':
        return publish(root, plan, campaigns, read(root / 'inputs.json'))
    check(os.getuid() == 0 and int(os.environ['SUDO_UID']) > 0, 'run measured entry via sudo')
    work = args.work or Path('/data') / ('idax-shale-' + args.batch)
    check(work.is_absolute() and work == work.resolve() and work.name == 'idax-shale-' + args.batch,
          'use an independent, canonical batch working directory')
    config = check_storage(work, read(source / 'target.json'))
    root.mkdir(parents=True, exist_ok=True)
    lock = dict(build=preflight(), source=str(source), target=config, plan_sha256=identity(plan),
                order={g['scenario']: [NAME[k] for k in g['order']] for g in plan['graphs']},
                scripts={str(p.relative_to(ROOT)):digest(p) for p in sorted(ROOT.glob('*/*.py'))})
    locked(root / 'protocol.json', canonical(lock) + b'\n')
    targets, manifest = await matrix.inputs(runtime, root, config, plan, campaigns)
    print('verified', len(campaigns), 'graphs, IDAX C and two research storage paths', flush=True)
    if args.stage == 'check':
        return
    work.mkdir(mode=0o755, exist_ok=True)
    check(work.stat().st_uid == 0 and not work.stat().st_mode & 0o022, 'work directory must be root-owned')
    selected = [g for g in plan['graphs'] if not args.scenario or args.scenario == g['scenario']]
    check(selected, 'selected scenario missing')
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    for graph in selected:
        name = graph['scenario']
        for mode in lock['order'][name]:
            location = root / mode / name
            previous = sorted(location.glob('attempt-*'))
            if previous:
                prior = read(previous[-1] / 'status.json')
                if prior['status'] == 'PASS':
                    audit_attempt(previous[-1], graph, campaigns[name], manifest, mode)
                    continue
                check(args.retry_reason and args.retry_reason.strip(), 'failed attempt requires --retry-reason')
            out = location / f'attempt-{len(previous)+1:03d}'
            out.mkdir(parents=True)
            status = dict(start_ns=time.time_ns(), status='FAIL', reason=args.retry_reason if previous else None)
            print(name, mode, out.name, flush=True)
            try:
                if mode == 'idax':
                    await idax(runtime, targets[IDAX], manifest, graph, source, campaigns[name], out)
                else:
                    await prototype(runtime, manifest, config, work, mode, graph, campaigns[name], out)
                audit_attempt(out, graph, campaigns[name], manifest, mode)
                status['status'] = 'PASS'
                print('PASS', flush=True)
            except BaseException as exc:
                status['error'] = repr(exc)
                raise
            finally:
                locked(out / 'status.json', canonical(dict(status, end_ns=time.time_ns())))
                publish(root, plan, campaigns, manifest)
        if args.first:
            break


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('check', 'run', 'report'))
    parser.add_argument('--source', type=Path, default=PROJECT / 'evaluation/branching/.artifacts/b16')
    parser.add_argument('--batch', default='s16')
    parser.add_argument('--work', type=Path)
    parser.add_argument('--scenario', choices=CELLS)
    parser.add_argument('--first', action='store_true')
    parser.add_argument('--retry-reason')
    asyncio.run(main(parser.parse_args()))
