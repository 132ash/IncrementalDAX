"""Run the locked four-way experiment on cpu-15. No sampling or conversion."""
import argparse
import asyncio
import json
from pathlib import Path
import re
import tempfile

from IDAX_sandbox.scripts.build_manifest import load_manifest
from evaluation.rollout.backends import (A_DEFAULTS, DROP, IDAX, STATIC, UPSTREAM, VARIANTS,
                                         ablation_policy, get_profile)
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS
from evaluation.rollout.events import check, identity
from evaluation.rollout.matrix import campaign_cases, campaign_workload, host_identity, validate_receipt
from evaluation.rollout.replay import Replay
from evaluation.rollout.runtime import load_asb_runtime, resolve_target
from evaluation.rollout.vm.damon import boot_args, check_upstream
from .audit import audit_run
from .setup.base import base_digest
from .plan import ARTIFACTS, DEFAULT_TARGET, frozen, schedule


def build_targets(config, batch):
    check(not config.get('drop_host_caches') and not config.get('backends')
          and all(config.get(k, v) is v for k, v in A_DEFAULTS.items()), 'unexpected global overrides')
    targets = {}
    for backend in VARIANTS.values():
        target = resolve_target(backend, dict(config, **ablation_policy(backend, fair=True), batch=batch, a_direct_io=True,
                                              require_prepared=True, drop_host_caches=False))
        targets[backend] = target
    check(targets[UPSTREAM]['build_id'] == targets[DROP]['build_id']
          and targets[STATIC]['build_id'] == targets[IDAX]['build_id'], 'inconsistent variant builds')
    return targets


async def preflight(runtime, targets, campaigns):
    builds = {}
    for backend in (UPSTREAM, IDAX):
        t = targets[backend]
        flavor = t['build_flavor']
        builds[flavor] = load_manifest(t['manifest_path'], flavor, verify=True)
    params = check_upstream(Path(builds['upstream']['source_dir']) / 'config/default.toml')
    prepared, bases, commands = {}, {}, {}
    for meta, _ in campaigns.values():
        task = meta['task_id']
        if task in prepared:
            continue
        workload = campaign_workload(meta)
        prepared[task], commands[task] = {}, {}
        memory = meta['resources']['memory_mib']
        for backend, target in targets.items():
            profile = get_profile(backend, fair=True)
            with tempfile.TemporaryDirectory() as temp:
                config = runtime.service_config(dict(target, memory_mib=memory), profile, target['kernel_profile'], Path(temp))
                commands[task][backend] = config['firecracker']['boot_args']
                check(commands[task][backend] == boot_args(memory), 'different DAMON configuration')
            kernel = runtime.load_kernel_profile(target['kernel_profile'])
            record = await runtime.ensure_prepared_image_caches(target, profile, kernel, [workload],
                                                                Path(target['image_cache_root']))
            check(record['reused'] and record['spec']['conversion_env'] == profile['env'],
                  'wrong prepared image environment')
            prepared[task][backend] = dict(root=record['root'], spec=record['spec'], files=record['files'])
        check(prepared[task][UPSTREAM] == prepared[task][DROP] and
              prepared[task][IDAX]['root'] != prepared[task][STATIC]['root'], 'wrong image reuse')
        bases[task] = {b: base_digest(prepared[task][b]) for b in (STATIC, IDAX)}
        check(bases[task][STATIC] == bases[task][IDAX], 'different S/C base payload or index')
        print(task, 'validated all four references, boot args and native base content', flush=True)
    return dict(fair=True, builds=builds, prepared=prepared, base_sha256=bases,
                guest_args=commands, damon=params)


def cases_for(plan, targets, host, meta):
    name = plan['scenario']
    order = plan['round_1_order'].split('|')
    backends = [VARIANTS[k] for k in order]
    scoped = {b: dict(t, scenario=name) for b, t in targets.items()}
    cases = campaign_cases(meta, backends, 2, targets=scoped, host=host,
                           wait='zero', verify=True, expected_rollouts=4, checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)
    expected = order + plan['round_2_order'].split('|')
    check([c['variant'] for c in cases] == expected, 'incorrect order')
    return cases, scoped


def verify_resume(folder, cases, seen, campaign=None, manifest=None):
    """Check on-disk receipts before trusting any successful prefix of a matrix."""
    path = folder / 'matrix.json'
    if not path.exists():
        return
    state = json.loads(path.read_text())
    check(state['cases'] == cases, 'different cases on resume')
    done = 0
    for index, a in enumerate(state['attempts'], 1):
        check(a['attempt'] == index and done < len(cases) and a['case'] == cases[done],
              'invalid attempt order')
        directory = folder / f'attempt-{index:04d}'
        result = json.loads((directory / 'result.json').read_text())
        if a['status'] != 'RUNNING':
            check(a['result'] == result and a['status'] == result['status'], 'changed attempt receipt')
        validate_receipt(a['case'], result)
        check(result['service_cleanup']['verified'] and result['run_id'] not in seen,
              'incomplete cleanup or reused run ID')
        seen.add(result['run_id'])
        if result['status'] == 'PASS':
            audit_run(directory, a['case'], result, campaign, manifest)
            done += 1


async def run(args):
    runtime = load_asb_runtime()
    from run_evaluation_matrix import execute_matrix
    host = host_identity()
    check(host['hostname'] == 'cpu-15' and host['kernel'] == '6.19.9-idax-asb-host', 'unexpected host')
    campaigns = frozen()
    config = json.loads(args.target.read_text())
    targets = build_targets(config, args.batch)
    out = ARTIFACTS / 'ablation' / args.batch
    manifest = dict(batch=args.batch, stage=args.stage, host=host, plan=schedule(),
                    campaign_ids={k: identity(m) for k, (m, _) in campaigns.items()},
                    **await preflight(runtime, targets, campaigns))
    manifest['config_ids'] = {p['scenario']: {c['backend']: c['config_id'] for c in
                              cases_for(p, targets, host, campaigns[p['scenario']][0])[0]}
                              for p in manifest['plan']}
    out.mkdir(parents=True, exist_ok=True)
    path = out / 'inputs.json'
    if path.exists():
        check(json.loads(path.read_text()) == manifest, 'resume requires identical batch inputs')
    else:
        runtime.write_json(path, manifest)
    print(f'{args.batch} verified 9 campaigns and 12 prepared image references', flush=True)
    if args.stage == 'check':
        return
    seen = set()
    for plan in manifest['plan']:
        name = plan['scenario']
        campaign = campaigns[name]
        meta, events = campaign
        cases, scoped = cases_for(plan, targets, host, meta)
        workload = campaign_workload(meta)
        folder = out / name
        context = dict(host=host, campaign=meta, inputs=identity(manifest))
        if args.resume:
            verify_resume(folder, cases, seen, campaign, manifest)

        async def runner(case, directory):
            def engine(backend, monitor):
                return Replay(backend, campaign, wait='zero', monitor=monitor, verify=True,
                              measure_rewards=True, checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)
            print(name, case['sequence'], case['variant'], directory.name, flush=True)
            backend = case['backend']
            target = dict(scoped[backend], expected_prepared=manifest['prepared'][meta['task_id']][backend])
            result = await runtime.run_case(case, workload, dict(mode='campaign'), target,
                                            directory, engine_factory=engine)
            if result['status'] == 'PASS':
                try:
                    check(result['run_id'] not in seen, 'reused run ID')
                    audit_run(directory, case, result, campaign, manifest)
                except (KeyError, ValueError, OSError, TypeError) as exc:
                    result.update(status='FAIL', failure_phase='audit', error=repr(exc))
                    runtime.write_json(directory / 'result.json', result)
            seen.add(result['run_id'])
            print(result['status'], result.get('elapsed_ns', 0) / 1e9, result.get('successful_rollouts'),
                  result.get('error') or result.get('first_difference') or '', flush=True)
            return result

        state = await execute_matrix(cases, folder, runner, context=context, resume=args.resume,
                                     retry_failed=bool(args.retry_reason), retry_reason=args.retry_reason,
                                     stop_on_failure=True)
        check(state['status'] == 'PASS', f"{name} failed: {folder / 'matrix.json'}")
    print('PASS', out, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('check', 'run'))
    parser.add_argument('--batch', required=True)
    parser.add_argument('--target', type=Path, default=DEFAULT_TARGET)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--retry-reason')
    args = parser.parse_args()
    if not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]*', args.batch) or (args.retry_reason and not args.resume):
        parser.error('use a simple batch name and --resume for a retry')
    asyncio.run(run(args))


if __name__ == '__main__':
    main()
