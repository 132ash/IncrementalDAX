"""Single-round, serial replay. The parent strategy and exporter are part of the case ID."""
import time

from evaluation.ablation.run import preflight
from evaluation.rollout.backends import VARIANTS, UPSTREAM, ablation_policy
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS
from evaluation.rollout.diagnostics import captured_feedback
from evaluation.rollout.events import canonical, check, identity
from evaluation.rollout.matrix import campaign_workload, host_identity, target_identity, validate_receipt
from evaluation.rollout.replay import Replay
from evaluation.rollout.runtime import load_asb_runtime, resolve_target
from .audit import audit_run, check_inputs, SYSTEMS
from .graphs import load_graphs, locked, read


def targets_for(config, batch):
    check(config.get('fair') is True and config.get('branching_zero') is True
          and not config.get('drop_host_caches') and config.get('require_prepared') is True
          and not config.get('images') and not config.get('backends')
          and not set(config).intersection(('hf_zero', 'hf_counters', 'guest_cache_policy', 'variant', 'env')),
          'need the offline, prepared branching target without overrides')
    return {b: resolve_target(b, dict(config, **ablation_policy(b, fair=True), batch=batch,
                                      parent_policy='restore', a_direct_io=True, a_damon=True))
            for b in sorted(SYSTEMS)}


def cases_for(graph, meta, targets, host, index):
    check(set(graph['order']) == set('ASC') and len(graph['order']) == 3
          and graph['events_sha256'] == meta['events_sha256'] and graph['task_id'] == meta['task_id']
          and graph['strategy'] == meta['strategy'], 'wrong graph or order')
    cases = []
    for variant in graph['order']:
        backend = VARIANTS[variant]
        target = targets[backend]
        config = identity(dict(target=target_identity(backend, target, meta), parent_policy='restore',
                               checkpoint_pause_ns=CHECKPOINT_PAUSE_NS, protocol='branching-v1'))
        row = dict(backend=backend, build_id=target['build_id'], build_flavor=target['build_flavor'],
                   host_id=identity(host), config_id=config, workload=meta['task_id'], workloads=[meta['task_id']],
                   rollout=meta['strategy'], round=1, think_time='zero', monitor_profile='light',
                   cache=False, verify=True, cold=False, memory_cap_gib=None, tool_check='execution',
                   a_direct_io=True, a_damon=True, require_prepared=True, storage=target['storage'],
                   resources=meta['resources'], source=meta['source'], campaign_id=meta['campaign_id'],
                   events_sha256=meta['events_sha256'], campaign_identity=identity(meta),
                   batch=target['batch'], scenario=graph['scenario'], sequence=index*3+len(cases)+1,
                   expected_rollouts=graph['terminal_paths'], expected_restores=graph['restores'],
                   parent_policy='restore', checkpoint_pause_ns=CHECKPOINT_PAUSE_NS,
                   **ablation_policy(backend, fair=True))
        row['case_id'] = identity(row)[:20]
        cases.append(row)
    return cases


async def inputs(runtime, root, config, plan, campaigns):
    targets = targets_for(config, root.name)
    host = host_identity()
    check(all(meta['host'] == host and meta['build_id'] == targets[UPSTREAM]['build_id']
              for meta, _ in campaigns.values()), 'sampling host or upstream changed')
    selection = {m['task_id']: SYSTEMS for m, _ in campaigns.values()}
    manifest = dict(batch=root.name, host=host, stage='run', plan_sha256=identity(plan),
                    campaign_ids={name: identity(meta) for name, (meta, _) in campaigns.items()},
                    config_ids={}, cases={},
                    **await preflight(runtime, targets, campaigns, selected=selection))
    for index, graph in enumerate(plan['graphs']):
        scenario = graph['scenario']
        meta, _ = campaigns[scenario]
        check_inputs(manifest, meta)
        cases = cases_for(graph, meta, targets, host, index)
        manifest['cases'][scenario] = cases
        manifest['config_ids'][scenario] = {c['backend']: c['config_id'] for c in cases}
    locked(root/'inputs.json', canonical(manifest) + b'\n')
    return targets, manifest


def context(manifest, meta):
    return dict(host=manifest['host'], campaign=meta, inputs=identity(manifest))


def validate_history(root, manifest, plan, campaigns):
    """Trust neither matrix summaries nor a manually edited successful prefix."""
    load_asb_runtime()
    from run_evaluation_matrix import matrix_fingerprint
    check(manifest['plan_sha256'] == identity(plan) and manifest['batch'] == root.name
          and manifest['campaign_ids'] == {k: identity(m) for k, (m, _) in campaigns.items()},
          'different batch or graph selection')
    seen, rows, failures = set(), [], []
    previous_end, gap = 0, False
    for index, g in enumerate(plan['graphs']):
        name = g['scenario']
        folder = root/'runs'/name
        meta, events = campaigns[name]
        cases = manifest['cases'][name]
        check(''.join(c['variant'] for c in cases) == g['order']
              and [c['sequence'] for c in cases] == list(range(3*index+1,3*index+4))
              and all(c['backend'] == VARIANTS[c['variant']] and c['scenario'] == name
                      and c['expected_restores'] == g['restores']
                      and c['expected_rollouts'] == g['terminal_paths'] for c in cases),
              'different variant schedule')
        if not (folder/'matrix.json').exists():
            gap = True
            continue
        state = read(folder/'matrix.json')
        ctx = context(manifest, meta)
        check(not gap and state['cases'] == cases and state['context'] == ctx
              and state['fingerprint'] == matrix_fingerprint(cases,ctx), 'wrong matrix or out-of-order run')
        pos = 0
        for n, a in enumerate(state['attempts'], 1):
            d = folder/f'attempt-{n:04d}'
            result = read(d/'result.json')
            check(pos < len(cases) and n == a['attempt'] and a['case'] == cases[pos]
                  and previous_end <= a['started_ns'] <= a.get('finished_ns', time.time_ns())
                  and (a['status']=='RUNNING' or (result == a['result'] and result['status'] == a['status'])),
                  'overlapping or altered attempts')
            previous_end = a.get('finished_ns', a['started_ns'])
            case = cases[pos]
            validate_receipt(case, result)
            check(result['service_cleanup']['verified'] and result['run_id'] not in seen,
                  'missing cleanup or repeated run')
            seen.add(result['run_id'])
            if result['status'] == 'PASS':
                rows.append(audit_run(d, case, result, (meta,events), manifest))
                pos += 1
            else:
                failures.append(dict(scenario=name, variant=case['variant'], attempt=n,
                                     phase=result.get('failure_phase', 'replay'), run_id=result['run_id'],
                                     reason=result.get('error') or result.get('first_difference',{}),
                                     receipt=str((d/'result.json').relative_to(root))))
        gap = pos != 3
    return rows, failures


async def execute(args):
    runtime = load_asb_runtime()
    from run_evaluation_matrix import execute_matrix
    root = args.root
    plan, campaigns = load_graphs(root)
    targets, manifest = await inputs(runtime, root, read(args.target), plan, campaigns)
    if args.stage == 'check':
        return
    done, failures = validate_history(root, manifest, plan, campaigns)
    seen = {r['run_id'] for r in done + failures}
    for index, graph in enumerate(plan['graphs']):
        name = graph['scenario']
        if args.first and index:
            break
        campaign = campaigns[name]
        meta, events = campaign
        workload = campaign_workload(meta)
        folder = root/'runs'/name
        original = captured_feedback(root/graph['source'], events)

        async def runner(case, directory):
            def engine(backend, monitor):
                return Replay(backend, campaign, wait='zero', monitor=monitor, verify=True,
                              measure_rewards=True, checkpoint_pause_ns=CHECKPOINT_PAUSE_NS,
                              parent_policy=case['parent_policy'], original_feedback=original)
            b = case['backend']
            target = dict(targets[b], scenario=name, sequence=case['sequence'],
                          expected_prepared=manifest['prepared'][meta['task_id']][b])
            print(name, case['variant'], directory.name, flush=True)
            result = await runtime.run_case(case, workload, dict(mode='campaign'), target, directory,
                                            engine_factory=engine)
            if result['status'] == 'PASS':
                try:
                    check(result['run_id'] not in seen, 'repeated run')
                    audit_run(directory, case, result, campaign, manifest)
                    from .cuts import cut_rows
                    cut_rows(result)
                except (KeyError, TypeError, ValueError, OSError, IndexError) as exc:
                    result.update(status='FAIL', failure_phase='audit', error=repr(exc))
                    runtime.write_json(directory/'result.json', result)
            seen.add(result['run_id'])
            print(result['status'], result.get('error') or str(result.get('first_difference') or '')[:600],
                  flush=True)
            if args.pack:
                from .setup.storage import pack_run
                try:
                    with runtime.writer_lock():
                        print('archive saved bytes', pack_run(result, read(args.target)), flush=True)
                except Exception as exc:
                    # Never overwrite a completed measurement with a storage failure.
                    # pack_completed retries after the matrix checkpoints the receipts.
                    print('archive deferred', repr(exc), flush=True)
            return result

        state = await execute_matrix(manifest['cases'][name], folder, runner, context=context(manifest, meta),
                                     resume=True, retry_failed=bool(args.retry_reason), retry_reason=args.retry_reason,
                                     stop_on_failure=True)
        if state['status'] != 'PASS':
            raise ValueError('retained unsuccessful attempt in '+str(folder))
        from .analysis.report import publish
        publish(root, manifest, plan, campaigns)
        if args.pack:
            from .setup.storage import pack_completed
            pack_completed(root, read(args.target))
