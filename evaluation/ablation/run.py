"""Prepare, check or replay locked experiments on cpu-15 without model sampling."""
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
from . import hf_cases
from .setup.base import base_digest
from .plan import ARTIFACTS, DEFAULT_TARGET, frozen, schedule


def build_targets(config, batch, *, hf=False, hf_zero=False):
    check(not config.get('drop_host_caches') and not config.get('backends')
          and not config.get('hf_zero') and not config.get('hf_counters')
          and all(config.get(k, v) is v for k, v in A_DEFAULTS.items()), 'unexpected global overrides')
    check(not hf_zero or (hf and re.fullmatch(r'hf-zero(?:-[a-zA-Z0-9_.-]+)?', batch)),
          'HF ZERO requires a controlled hf-zero batch')
    if hf:
        config = dict(config, hf_counters=True, hf_zero=hf_zero)
    targets = {}
    for backend in VARIANTS.values():
        target = resolve_target(backend, dict(config, **ablation_policy(backend, fair=True), batch=batch, a_direct_io=True,
                                              require_prepared=True, drop_host_caches=False))
        targets[backend] = target
    check(targets[UPSTREAM]['build_id'] == targets[DROP]['build_id']
          and targets[STATIC]['build_id'] == targets[IDAX]['build_id'], 'inconsistent variant builds')
    return targets


async def preflight(runtime, targets, campaigns, *, selected=None):
    builds = {}
    for backend in (UPSTREAM, IDAX):
        t = targets[backend]
        flavor = t['build_flavor']
        builds[flavor] = load_manifest(t['manifest_path'], flavor, verify=True)
    params = check_upstream(Path(builds['upstream']['source_dir']) / 'config/default.toml')
    prepared, bases, commands = {}, {}, {}
    for meta, _ in campaigns.values():
        task = hf_cases.image_key(meta)
        if task in prepared:
            continue
        workload = campaign_workload(meta)
        prepared[task], commands[task] = {}, {}
        memory = meta['resources']['memory_mib']
        for backend, target in targets.items():
            if selected and backend not in selected[task]:
                continue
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
        if not selected:
            check(prepared[task][UPSTREAM] == prepared[task][DROP], 'wrong upstream image reuse')
        bases[task] = {b: base_digest(prepared[task][b]) for b in (STATIC, IDAX) if b in prepared[task]}
        if len(bases[task]) == 2:
            check(prepared[task][IDAX]['root'] != prepared[task][STATIC]['root'], 'shared S/C cache')
            check(bases[task][STATIC] == bases[task][IDAX], 'different S/C base payload or index')
        print(task, 'validated', len(prepared[task]), 'references, boot args and native base content', flush=True)
    return dict(fair=True, builds=builds, prepared=prepared, base_sha256=bases,
                guest_args=commands, damon=params)


def cases_for(plan, targets, host, meta):
    name = plan['scenario']
    if 'input' in plan:
        check(plan['input'] == 'image', 'HF replay requires offline image inputs')
        backend = VARIANTS[plan['variant']]
        scoped = {backend: dict(targets[backend], scenario=name, sequence=plan['sequence'],
                                parent_policy=plan['parent'],
                                expected_restores=int(plan['restores']))}
        cases = campaign_cases(meta, [backend], 1, targets=scoped, host=host, wait='zero', verify=True,
                               expected_rollouts=4, checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)
        return cases, scoped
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
    hf = args.cases is not None
    out = ARTIFACTS / 'ablation' / args.batch
    if hf:
        check(args.batch not in ('fair-1215', 'zero-1215'), 'use a separate controlled batch')
        plan_rows, campaigns = hf_cases.campaigns_for(args.cases, out)
    else:
        plan_rows, campaigns = schedule(), frozen()
    config = json.loads(args.target.read_text())
    targets = build_targets(config, args.batch, hf=hf, hf_zero=args.hf_zero)
    if args.stage == 'prepare':
        await hf_cases.prepare(runtime, targets, campaigns, plan_rows)
        return
    manifest = dict(batch=args.batch, stage='run' if hf else args.stage, host=host, plan=plan_rows,
                    campaign_ids={k: identity(m) for k, (m, _) in campaigns.items()},
                    **await preflight(runtime, targets, campaigns,
                                      selected=hf_cases.required(plan_rows) if hf else None))
    manifest['config_ids'] = {p['scenario']: {c['backend']: c['config_id'] for c in
                              cases_for(p, targets, host, campaigns[p['scenario']][0])[0]}
                              for p in manifest['plan']}
    out.mkdir(parents=True, exist_ok=True)
    path = out / ('preflight.json' if hf and args.stage == 'check' else 'inputs.json')
    if hf and (out / 'preflight.json').exists():
        check(json.loads((out / 'preflight.json').read_text()) == manifest, 'changed HF batch since check')
    if path.exists():
        check(json.loads(path.read_text()) == manifest, 'resume requires identical batch inputs')
    else:
        runtime.write_json(path, manifest)
    print(args.batch, 'verified', len(set(manifest['campaign_ids'].values())), 'campaigns', flush=True)
    if args.stage == 'check':
        return
    seen, accepted = set(), []
    if hf:
        graphs = {p['input']: campaigns[p['scenario']] for p in manifest['plan']}
    for plan in manifest['plan']:
        name = plan['scenario']
        campaign = campaigns[name]
        meta, events = campaign
        cases, scoped = cases_for(plan, targets, host, meta)
        workload = campaign_workload(meta)
        folder = (out / 'runs' if hf else out) / name
        context = dict(host=host, campaign=meta, inputs=identity(manifest))
        if args.resume or hf:
            verify_resume(folder, cases, seen, campaign, manifest)

        async def runner(case, directory):
            def engine(backend, monitor):
                return Replay(backend, campaign, wait='zero', monitor=monitor, verify=True,
                              measure_rewards=True, checkpoint_pause_ns=CHECKPOINT_PAUSE_NS,
                              parent_policy=case.get('parent_policy', 'resume'))
            print(name, case['sequence'], case['variant'], directory.name, flush=True)
            backend = case['backend']
            target = dict(scoped[backend], expected_prepared=manifest['prepared'][hf_cases.image_key(meta)][backend])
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

        state = await execute_matrix(cases, folder, runner, context=context, resume=args.resume or hf,
                                     retry_failed=bool(args.retry_reason), retry_reason=args.retry_reason,
                                     stop_on_failure=True)
        check(state['status'] == 'PASS', f"{name} failed: {folder / 'matrix.json'}")
        if hf:
            passed, = (a for a in state['attempts'] if a['status'] == 'PASS')
            directory = folder / f"attempt-{passed['attempt']:04d}"
            accepted.append(audit_run(directory, passed['case'], passed['result'], campaign, manifest))
            if len(accepted) in (3, len(manifest['plan'])):
                from .analysis.hf_next import write_results, report
                metrics, cuts = write_results(out, accepted, graphs)
                check(len(metrics) == len(accepted) and len(cuts) == len(accepted) * 3,
                      'incomplete measured HF replay or checkpoint rows')
                print('HF audit:', len(accepted), 'runs,', len(cuts), 'cuts,',
                      sum(r['passed'] for r in accepted), 'paths passed', flush=True)
                if len(accepted) == len(manifest['plan']):
                    (out / 'report.md').write_text(report(metrics, cuts))
    print('PASS', out, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('prepare', 'check', 'run'))
    parser.add_argument('--cases', type=Path, help='frozen offline HF TVCache case list (image only)')
    parser.add_argument('--hf-zero', action='store_true', help='use the isolated HF ZERO build with --cases')
    parser.add_argument('--batch', required=True)
    parser.add_argument('--target', type=Path, default=DEFAULT_TARGET)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--retry-reason')
    args = parser.parse_args()
    if args.hf_zero and (not args.cases or args.batch == 'hf-next'):
        parser.error('use a separate batch and --cases for the HF ZERO build')
    if args.stage == 'prepare' and not args.cases:
        parser.error('use evaluation/run.sh ablation prepare for the default matrix')
    if not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]*', args.batch) or (args.retry_reason and not args.resume):
        parser.error('use a simple batch name and --resume for a retry')
    asyncio.run(run(args))


if __name__ == '__main__':
    main()
