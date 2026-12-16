"""Recompute one A/S/C row from the sealed graph, host series and VM receipts."""
from collections import Counter
from math import isfinite
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity, provenance
from evaluation.ablation import audit as fair
from evaluation.rollout.backends import IDAX, STATIC, UPSTREAM, get_profile
from evaluation.rollout.capture_report import fields, key
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS, audit_tree
from evaluation.rollout.events import canonical, check, identity
from evaluation.rollout.replay import physical_events
from evaluation.rollout.replay.parent import audit_replacements, check_restore_graph
from evaluation.rollout.vm.damon import STATIC_ARGS, boot_args

ZERO_FIRECRACKER_SHA256 = 'a601d7fbe7e4ef3198ef3c642dda53ae09416c32cb15afee2aef1abb7bb3a508'
SYSTEMS = {UPSTREAM, STATIC, IDAX}


def check_inputs(manifest, meta):
    """Check all three configurations before use and again from archived metadata."""
    task = meta['task_id']
    check(manifest['fair'] is True and manifest['damon'] == dict(t.split('=') for t in STATIC_ARGS.split()),
          'wrong DAMON parameters')
    for flavor in ('upstream', 'integrated'):
        build = manifest['builds'][flavor]
        check(build_identity(build) == build['build_id']
              and all(build[k] == v for k, v in provenance(flavor, fair=True).items()),
              'invalid locked build ' + flavor)
    integrated = manifest['builds']['integrated']
    check(integrated['artifacts']['firecracker']['sha256'] == ZERO_FIRECRACKER_SHA256,
          'expected the locked explicit ZERO exporter')
    prepared, bases = manifest['prepared'][task], manifest['base_sha256'][task]
    memory = 8192
    check(meta['resources'] == dict(memory_mib=memory, vcpu=2)
          and manifest['guest_args'][task] == dict.fromkeys(SYSTEMS, boot_args(memory)),
          'wrong VM resources or DAMON bounds')
    check(prepared.keys() == SYSTEMS and prepared[STATIC]['root'] != prepared[IDAX]['root']
          and bases[STATIC] == bases[IDAX] and set(bases[IDAX]) == {'root.nodes', 'base.data', 'base.index'}
          and all(len(bytes.fromhex(v)) == 32 for v in bases[IDAX].values()),
          'wrong prepared image inventory or native base mismatch')
    for backend, entry in prepared.items():
        profile = get_profile(backend, fair=True)
        spec = entry['spec']
        check(spec['conversion_env'] == profile['env']
              and spec['build_id'] == manifest['builds'][profile['build_flavor']]['build_id']
              and spec['images'] == prepared[UPSTREAM]['spec']['images'] and len(spec['images']) == 1
              and spec['images'][0].endswith('@' + meta['image']['digest']),
              'different preflight build, profile or input image')


def _lifecycle(r, case, meta):
    """Match actual launches to successful CLI operations, including owner restores."""
    rows = r['events']
    physical = physical_events(rows)
    launches = {e['sandbox_id']: e for e in physical if e['kind'] == 'FORK'}
    counts = Counter(e['kind'] for e in rows)
    saves = [e for e in rows if e['kind'] == 'SNAPSHOT']
    restores = counts['FORK'] + (0 if meta['strategy'] == 'beam-search' else len(saves))
    starts = counts['START']
    ops = Counter(item['operation'] for item in r['lifecycle'])
    check(len(rows) == meta['event_count'] and len({e['event_id'] for e in physical}) == len(physical)
          and all(e['run_id'] == r['run_id'] and e['status'] == 'PASS' for e in physical),
          'missing, duplicate or foreign events')
    check(case['parent_policy'] == r['parent_policy'] == 'restore'
          and r['physical_restores'] == case['expected_restores'] == restores == len(launches)
          and ops == Counter(start=starts, fork=restores, snapshot=len(saves))
          and starts + restores == len(r['vm_lifetimes'])
          and len(saves) == counts['RELEASE'] == len(r['snapshot_lifetimes'])
          and {e['checkpoint_id'] for e in saves} == {s['checkpoint_id'] for s in r['snapshot_lifetimes']},
          'missing VM, snapshot or physical restore')
    for item in r['lifecycle']:
        if item['operation'] == 'fork':
            e = launches[item['sandbox_id']]
            check(item['snapshot_id'] == e['snapshot_id'] and item['restore_request_ns'] > 0
                  and item['reconnect_ns'] >= 0
                  and 0 < item['executable_ready_ns'] <= e['elapsed_ns'] - e['vm_queue_ns'],
                  'different restore snapshot or readiness time')
    check(len({item['sandbox_id'] for item in r['lifecycle'] if item['operation'] == 'fork'}) == restores,
          'duplicate restore receipt')
    check(counts['TERMINAL'] == counts['VERIFY'] == len(r['terminal']) == case['expected_rollouts']
          and all(t['sample'] for t in r['terminal'])
          and counts['TOOL'] == r['planned_tools'] == r['returned_tools']
          and all(e['execution_match'] is True for e in rows if e['kind'] == 'TOOL'),
          'missing terminal, verification or tool')
    check(r['timing']['wait_requested_ns'] == r['timing']['wait_actual_ns'] == 0
          and all(e['requested_ns'] == e['actual_ns'] == 0 for e in rows if e['kind'] == 'MODEL_WAIT')
          and all(e['checkpoint_pause_requested_ns'] == CHECKPOINT_PAUSE_NS <= e['checkpoint_pause_ns']
                  <= e['elapsed_ns'] for e in saves)
          and sum(e['checkpoint_pause_ns'] for e in saves) == r['timing']['checkpoint_pause_ns'],
          'different wait or checkpoint pause')
    if meta['strategy'] == 'oracle-tvcache':
        prefix = meta['offline_prefix']
        audit_tree(prefix, rows)
        check(prefix['executed_tools'] == counts['TOOL'] == prefix['original_tools'] - prefix['shared_tools']
              and prefix['snapshots'] == len(saves) and prefix['forks'] == counts['FORK'],
              'different TVCache execution')
    audit_replacements(r, meta['strategy'])
    return dict(starts=starts, snapshots=len(saves), forks=counts['FORK'], physical_restores=restores,
                tools=counts['TOOL'])


def _decisions(events, rows):
    """Retain evidence for each shared tool, including nondeterministic build output.

    Oracle reuse requires exact feedback. BPO and beam branch from one actual
    execution. Preserve their drift without changing the recorded search.
    """
    cuts = {}
    for event in events:
        if event['kind'] == 'SNAPSHOT':
            cuts[key(event)] = event['seq']
    shared, changes, decisions, verifiers, rewards = [], [], [], {}, {}
    for event, row in zip(events, rows, strict=True):
        p, kind, eid = event['payload'], event['kind'], event['event_id']
        if kind == 'TOOL' and event['seq'] < cuts.get(key(event), -1):
            observed = row['observed']
            different = [k for k, v in p['expected'].items() if observed.get(k) != v]
            if p['feedback_id'] != row['feedback_id']:
                different.append('feedback_id')
            check(row['strict_match'] is (not different) and (not p.get('oracle_shared') or not different),
                  'wrong shared feedback match')
            shared.append((eid, row['feedback_id'], observed))
            if different:
                changes.append(dict(fields(event, 'event_id branch_id turn_id'), fields=different,
                                    expected_feedback_id=p['feedback_id'], actual_feedback_id=row['feedback_id'],
                                    detail=row.get('feedback_change')))
        elif kind == 'SCORE':
            check('command' in p and type(row.get('score')) is int and row['score'] == p['score'],
                  'missing or different public check result')
            decisions.append((eid, row['branch_id'], p.get('check_id'), row['score']))
        elif kind in ('PRUNE', 'SELECT'):
            check(row['decision'] == p, 'different search decision')
            decisions.append((eid, row['branch_id'], row['decision']))
        elif kind == 'VERIFY':
            branch = row['branch_id']
            rewards[branch] = row['task_reward']
            verifiers[branch] = fields(row['verifier'], 'exit_code pytest patch_conflict')
    return dict(shared_tools=len(shared), shared_feedback_diffs=len(changes),
                shared_feedback_changes=canonical(changes).decode(), shared_feedback_sha256=identity(shared),
                selection_sha256=identity(decisions), rewards=canonical(rewards).decode(),
                verifiers=canonical(verifiers).decode())


def audit_run(directory, case, result, campaign, manifest):
    """Accept only a complete, clean physical replay of the selected logical graph."""
    directory = Path(directory)
    meta, events = campaign
    r = result
    check_inputs(manifest, meta)
    check_restore_graph(meta, events)
    expected = sum(e['kind'] == 'TERMINAL' for e in events)
    check(case['backend'] in SYSTEMS and meta['source'] == 'live_llm' and meta['network'] == 'offline'
          and r['damon_exit_checks'] is True and (meta['strategy'] == 'beam-search' or expected == 4)
          and len({e['group_id'] for e in events}) == 1, 'wrong strategy, source or guest audit policy')
    fair._audit_request(directory, case, r, meta, manifest, expected_rollouts=expected)
    counts = _lifecycle(r, case, meta)
    cold, paths, build = fair._audit_image(directory, r, meta, manifest)
    fair._audit_machine(r, paths, build, meta['resources'],
                        expected_vms=counts['starts'] + counts['physical_restores'], require_ram=True)
    fair._audit_monitor(directory, r, cold['checked_ns'])
    fair._audit_graph(r, events)
    decisions = _decisions(events, r['events'])
    times = fair._breakdown(r, meta, require_io=True, allow_early_stop=True)
    check(isfinite(r['elapsed_ns']) and r['elapsed_ns'] > 0, 'invalid wall time')
    io = r['io_delta']
    return dict(
        **fields(case, 'batch scenario variant sequence backend build_id config_id host_id'),
        task_id=meta['task_id'], strategy=meta['strategy'], campaign=meta['campaign_id'],
        events_sha256=r['events_sha256'], run_id=r['run_id'], status=r['status'],
        receipt=f"runs/{case['scenario']}/{directory.name}/result.json",
        image_digest=meta['image']['digest'], guest_kernel_sha256=r['guest_kernel_sha256'],
        firecracker_sha256=build['artifacts']['firecracker']['sha256'],
        memory_peak_bytes=r['memory_peak_bytes'], peak_gib=r['memory_peak_bytes'] / 2**30,
        gib_s=r['memory_gib_seconds'], elapsed_ns=r['elapsed_ns'], elapsed_s=r['elapsed_ns'] / 1e9,
        read_bytes=io['rbytes'], write_bytes=io['wbytes'], io_bytes=io['rbytes'] + io['wbytes'],
        live_peak=r['peak_live'], completed=r['completed_rollouts'], verified=r['verified_rollouts'],
        passed=r['successful_rollouts'], feedback_diffs=len(r['different_tool_ids']),
        model_wait_s=r['timing']['wait_actual_ns'] / 1e9, cleanup_verified=r['service_cleanup']['verified'],
        **counts, **decisions, **fields(times, 'checkpoint_pauses_s create_sum_s handoff_sum_s '
                                      'executable_ready_sum_s first_fork_tools first_fork_read_bytes '
                                      'first_fork_write_bytes installed_pages'))
