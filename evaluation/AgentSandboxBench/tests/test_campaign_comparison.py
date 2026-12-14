"""Evidence required for each v2 attribution and restart."""
import copy
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parents[1] / 'scripts')]
from evaluation.rollout.backends import A_DEFAULTS
from evaluation.rollout.comparison import A, C, paired_rows, verification_index, verification_run
from evaluation.rollout.events import identity, load_campaign
from evaluation.rollout.capture_report import system_comparison
from evaluation.rollout.matrix import campaign_cases, validate_receipt
from evaluation_runtime import merge_monitor
from export_paper_artifacts import aggregate_rows, audit_records, collect_records, export, figure_rows, flattened, series_key
from run_evaluation_matrix import execute_matrix, matrix_fingerprint


def sample(backend, **changes):
    meta, _ = load_campaign(ROOT / 'evaluation/workloads/campaigns/offline-smoke/campaign.json')
    case, = campaign_cases(meta, [backend], 1, host={'kernel': 'host'}, verify=True)
    options = {key: changes.pop(key, default) for key, default in A_DEFAULTS.items()}
    case.update(**options, trace_version=2, source_split='fixture', cache_enabled=False,
                build_id='stock' if backend == A else 'integrated',
                guest_kernel_release='6.1.175' if backend == A else '6.19.9-idax-asb-guest',
                run_id='run-' + backend, status='PASS', replay_equivalent=True, infra_status='ok',
                service_cleanup=dict(verified=True, processes=[], errors=[], source_fds=[], unexpected_vms=[], ublk=[]),
                completed_rollouts=2, expected_rollouts=2, verified_rollouts=2, successful_rollouts=1,
                elapsed_ns=10**9, body_direct_io=backend != A, durable_flush='unknown' if backend == A else True,
                effective=dict(ksm=False, damon=backend == A and options['a_damon'],
                               lower_direct_io=backend == C or options['a_direct_io'], upper_direct_io=backend == C,
                               free_page_reporting=True, envd='version',
                               allow_internet_access=False, vmm_direct=True,
                               vmm_cache='Unsafe' if backend == A else 'Writeback'))
    case.update(changes)
    return case


def live(backend, verify, **options):
    row = sample(backend, source_split="live_llm", verify=verify,
                 run_id=("check-" if verify else "time-") + backend, elapsed_ns=9*10**9 if verify else 10**9,
                 verified_rollouts=2 if verify else 0, successful_rollouts=int(verify),
                 events=[dict(kind="MODEL_WAIT", status="PASS", event_id="e0", requested_ns=10)],
                 timing=dict(wait_requested_ns=10), terminal=[], **options)
    for i in range(2):
        branch = dict(group_id="g", branch_id=str(i))
        row["terminal"].append(dict(branch, sample=True, task_reward=i if verify else None, terminal_reason="stop"))
        result = dict(task_reward=i) if verify else dict(verification="deferred")
        row["events"].append(dict(branch, kind="VERIFY", status="PASS", event_id=f"e{i+1}", **result))
    return row


class ComparisonTests(unittest.TestCase):
    def test_system_report_counts_natural_zeroes_and_rejects_unbalanced_runs(self):
        meta = dict(strategy="cold-grpo", source="live_llm")
        group = dict(coverage=dict(terminal_reasons={"stop": 2}))
        capture = dict(samples=2, status="PASS", cleanup_verified=True, groups={"g0": group},
                       strategy_covered=True)
        state = dict(status="PASS", attempts=[], cases=[])
        audits = []
        for i, b in enumerate((A, C, C, A)):
            row = live(b, True, require_prepared=True, image_cache_reused=True, prepared_cache_verified=True,
                       storage={k: {"device": "8:1"} for k in ("runtime", "image_cache")},
                       memory_peak_bytes=2**30, memory_gib_seconds=6)
            row["successful_rollouts"] = 0
            row["terminal"][1]["task_reward"] = row["events"][2]["task_reward"] = 0
            row.update(round=i // 2 + 1, source="live_llm", campaign_identity=identity(meta),
                       elapsed_ns=(i+1)*10**9, run_id=f"run-{i}")
            case = {k: row[k] for k in ("backend", "campaign_identity", "source", "verify", "think_time",
                                        "monitor_profile", "cache", "cold", "require_prepared", "round")}
            case["case_id"] = row["case_id"] = identity(case)[:20]
            state["cases"].append(case)
            state["attempts"].append(dict(case=case, result=row))
            audits.append(dict(replay_equivalent=True, reproduced=2, returned_tools=2, planned_tools=2))
        summary = system_comparison(meta, capture, state, audits)
        self.assertEqual(summary["status"], "PAIRED", summary)
        self.assertEqual(summary["metrics"]["rollouts_per_hour"][A], 2880)
        group["coverage"]["terminal_reasons"] = {"depth_limit": 2}
        self.assertEqual(system_comparison(meta, capture, state, audits)["status"], "EXCLUDED")
        group["coverage"]["terminal_reasons"] = {"stop": 2}
        state["attempts"] = state["attempts"][:2] + state["attempts"][2:][::-1]
        self.assertEqual(system_comparison(meta, capture, state, audits)["status"], "EXCLUDED")

    def test_a_settings_isolate_pairs_statistics_and_verification(self):
        rows = []
        for direct in (False, True):
            for damon in (False, True):
                opts = dict(a_direct_io=direct, a_damon=damon)
                rows.extend(sample(name, **opts) for name in (A, C))
                a, c = rows[-2:]
                exported = flattened(a)
                self.assertIs(exported['lower_direct_io'], direct)
                self.assertIs(exported['upper_direct_io'], False)
                self.assertIs(exported['damon'], damon)
                self.assertIs(exported['body_direct_io'], False)
                for key in opts:
                    other = dict(opts, **{key: not opts[key]})
                    self.assertFalse(paired_rows([a, sample(C, **other)]))
                    self.assertNotEqual(series_key(flattened(c)), series_key(flattened(sample(C, **other))))
                    checks = verification_index([live(C, True, **other)])
                    self.assertIsNone(verification_run(live(C, False, **opts), checks))
        elapsed = [p for p in paired_rows(rows) if p.get('metric') == 'elapsed_ns']
        self.assertEqual(len(elapsed), 4)
        for pair in elapsed:
            self.assertIs(pair['reference_lower_direct_io'], pair['a_direct_io'])
            self.assertIs(pair['reference_upper_direct_io'], False)
            self.assertIs(pair['reference_damon'], pair['a_damon'])
        stats = aggregate_rows([flattened(r) for r in rows])
        self.assertEqual(len([s for s in stats if s['metric'] == 'elapsed_s']), 8)

    def test_legacy_settings_are_separate_from_explicit_off(self):
        opts = dict(a_direct_io=False, a_damon=False)
        a, c = [sample(name, **opts) for name in (A, C)]
        old_a, old_c = copy.deepcopy([a, c])
        for row in (old_a, old_c):
            for key in opts:
                row.pop(key)
            row['effective'].pop('lower_direct_io')
            row['effective'].pop('upper_direct_io')
        self.assertFalse(paired_rows([old_a, c]))
        self.assertFalse(paired_rows([a, old_c]))
        self.assertNotEqual(series_key(flattened(old_c)), series_key(flattened(c)))
        pairs = [r for r in paired_rows([old_a, old_c, a, c]) if r.get('metric') == 'elapsed_ns']
        self.assertEqual({r['a_direct_io'] for r in pairs}, {None, False})
        self.assertEqual({r['a_damon'] for r in pairs}, {None, False})

    def test_incomplete_or_contradictory_switch_evidence_is_rejected(self):
        row = live(A, True, a_direct_io=True, a_damon=False)
        for key in ('lower_direct_io', 'upper_direct_io', 'damon'):
            for value in (not row['effective'][key], 'unknown', None, int(row['effective'][key])):
                bad = dict(row, effective=dict(row['effective'], **{key: value}))
                self.assertFalse(verification_index([bad]))
                self.assertFalse(figure_rows('fig2_macro_latency_cpu', [bad]))
                self.assertEqual(audit_records([bad])['status'], 'FAIL')
        for key in A_DEFAULTS:
            partial = row.copy()
            partial.pop(key)
            self.assertFalse(verification_index([partial]))
            self.assertFalse(verification_index([dict(row, **{key: int(row[key])})]))
        self.assertFalse(verification_index([dict(row, body_direct_io=True)]))

    def test_integrated_limits_are_checked_independently_of_upstream(self):
        limits = dict(tools_readahead_kib=128, root_readahead_kib=128, percpu_pagelist_high_fraction=128)
        a = sample(A, guest_capabilities=[dict(limits, percpu_pagelist_high_fraction=0)])
        self.assertEqual(paired_rows([a, sample(C, guest_capabilities=[limits])])[0]['status'], 'PAIRED')
        for caps in ([limits, {}], [limits, dict(limits, root_readahead_kib=8192)]):
            c = sample(C, guest_capabilities=caps)
            pair, = paired_rows([a, c])
            self.assertIn('guest limits', pair['reason'])
            self.assertIsNone(flattened(c)['root_readahead_kib'])

    def test_separate_verification_never_transfers_scores_or_durations(self):
        measured = [live(A, False), live(C, False)]
        orphan, = paired_rows(measured)
        self.assertEqual(orphan['status'], 'EXCLUDED')
        self.assertFalse(figure_rows('fig2_macro_latency_cpu', measured))
        checks = [live(A, True), live(C, True)]
        checks[0]['terminal'].reverse()
        failed = dict(checks[0], run_id='failed', status='FAIL')
        records = [failed, *measured, *checks]
        pairs = paired_rows(records)
        inline, = [p for p in pairs if p['verify'] and p['metric']=='elapsed_ns']
        self.assertEqual(inline['before'], 9*10**9)
        timed = {p['metric']: p for p in pairs if not p['verify']}
        self.assertEqual(timed['elapsed_ns']['before'], 10**9)
        self.assertEqual(timed['elapsed_ns']['reference_verification_run'], checks[0]['run_id'])
        self.assertEqual(timed['elapsed_ns']['target_verification_run'], checks[1]['run_id'])
        self.assertNotIn('verified_success_per_hour', timed)
        with tempfile.TemporaryDirectory() as temp, patch('export_paper_artifacts.plot_figure'):
            directory = Path(temp) / 'paper'
            result = export(records, directory, audit=True)
            self.assertEqual(result['manifest']['failed_samples'], 1)
            with (directory / 'measurements.csv').open() as file:
                rows = list(csv.DictReader(file))
            self.assertEqual([r['verification_source'] for r in rows],
                             ['missing', 'separate', 'separate', 'inline', 'inline'])
            self.assertEqual(rows[1]['verification_run_id'], checks[0]['run_id'])
            self.assertEqual(rows[1]['verified_rollouts'], '0')
            self.assertEqual(rows[1]['successful_rollouts'], '')
            self.assertEqual(measured[0]['successful_rollouts'], 0)

    def test_two_matrix_roots_keep_attempts_and_check_frozen_identity(self):
        meta, _ = load_campaign(ROOT / 'evaluation/workloads/campaigns/offline-smoke/campaign.json')
        meta['source'] = 'live_llm'
        with tempfile.TemporaryDirectory() as temp:
            measured, verified = Path(temp) / 'measure', Path(temp) / 'verify'
            for folder, verify in ((measured, False), (verified, True)):
                folder.mkdir()
                cases = campaign_cases(meta, [A, C], 1, verify=verify, host={'kernel': 'host'},
                                       targets={A: dict(build_id='stock'), C: dict(build_id='integrated')})
                attempts = []
                for i, case in enumerate(cases):
                    result = live(case['backend'], verify, tool_check=case['tool_check'],
                                  planned_tools=0, returned_tools=0)
                    result.update(case_id=case['case_id'], config_id=case['config_id'])
                    attempts.append(dict(attempt=i+1, case=case, result=result, status='PASS'))
                state = dict(cases=cases, context=dict(campaign=meta), attempts=attempts)
                (folder / 'matrix.json').write_text(json.dumps(state))
            records, inventory = collect_records(measured, verified)
            self.assertEqual(len(records), inventory['total_attempts'])
            for row in records:
                self.assertEqual({key: row[key] for key in A_DEFAULTS}, A_DEFAULTS)
            self.assertEqual(audit_records(records, inventory)['status'], 'PASS')
            self.assertEqual({p['verify'] for p in paired_rows(records) if p['status']=='PAIRED'}, {True, False})
            with self.assertRaisesRegex(ValueError, 'overlap'):
                collect_records(temp, verified)
            with self.assertRaisesRegex(ValueError, 'overlap'):
                collect_records(verified, verified)
            with self.assertRaisesRegex(ValueError, 'light'):
                collect_records(verified, measured)
            state['context']['campaign']['campaign_id'] = 'other'
            (verified / 'matrix.json').write_text(json.dumps(state))
            records, inventory = collect_records(measured, verified)
            self.assertEqual(audit_records(records, inventory)['status'], 'FAIL')
            self.assertEqual({r['status'] for r in paired_rows(records)}, {'EXCLUDED'})

    def test_verification_requires_unique_matching_clean_light_receipts(self):
        left, right, check = live(A, False), live(C, False), live(C, True)
        a = live(A, True)
        for changes in (dict(run_id=right['run_id']), dict(campaign_id='other'), dict(campaign_identity='other'),
                        dict(round=2), dict(resources={'vcpu': 1}), dict(build_id='other'),
                        dict(config_id='other'), dict(host_id='other'), dict(guest_kernel_release='other'),
                        dict(monitor_profile='calibrated'), dict(feedback_policy='shell-v1'),
                        dict(storage={'runtime': {'device': '1:2'}}), dict(cold=True), dict(cache_enabled=True),
                        dict(think_time='zero'), dict(service_cleanup=dict(check['service_cleanup'], ublk=['leak'])),
                        dict(events=check['events'][:-1]), dict(verified_rollouts=1), dict(terminal=[]),
                        dict(replay_equivalent=False), dict(status='FAIL'), dict(receipt_error='bad receipt'),
                        dict(events=[dict(check['events'][0], requested_ns=0), *check['events'][1:]])):
            with self.subTest(changes=changes):
                pairs = paired_rows([a, left, right, dict(check, **changes)])
                timed, = [r for r in pairs if not r['verify']]
                self.assertEqual(timed['status'], 'EXCLUDED')
        for extra in ([], [check, dict(check, run_id='duplicate')]):
            timed, = [p for p in paired_rows([a, left, right, *extra]) if not p['verify']]
            self.assertEqual(timed['status'], 'EXCLUDED')
        bad = dict(right, verified_rollouts=1, successful_rollouts=1)
        timed, = [p for p in paired_rows([a, left, bad, check]) if not p['verify']]
        self.assertEqual(timed['status'], 'EXCLUDED')

    def test_export_separates_strict_and_declared_matches(self):
        row = sample(A, feedback_policy='shell-v1', strict_equivalent=False,
                     events=[dict(kind='TOOL', normalized_fields=['ls_mtime']), dict(kind='VERIFY')],
                     storage=dict(runtime=dict(device='8:1', filesystem='ext4')))
        result = flattened(row)
        self.assertFalse(result['strict_equivalent'])
        self.assertTrue(result['replay_equivalent'])
        self.assertEqual(result['feedback_policy'], 'shell-v1')
        self.assertEqual(result['normalized_tool_count'], 1)
        self.assertEqual(result['runtime_device'], '8:1')
        self.assertIsNone(flattened(sample(A))['strict_equivalent'])

    def test_scopes_and_zero_denominator(self):
        a, c = sample(A, memory_peak_bytes=0), sample(C, memory_peak_bytes=7)
        pairs = paired_rows([a, c])
        self.assertEqual({p['scope'] for p in pairs}, {'system'})
        p, = [r for r in pairs if r['metric'] == 'memory_peak_bytes']
        self.assertIsNone(p['percent_change'])
        self.assertEqual(p['difference'], 7)
        self.assertEqual({r['before'] for r in pairs if r['metric']=='verified_success_per_hour'}, {3600})
        self.assertFalse(figure_rows('fig2_macro_latency_cpu', [a, c]))

    def test_missing_inconsistent_and_unsupported_evidence(self):
        a, c = sample(A), sample(C)
        for changes in (dict(build_id=''), dict(host_id=None), dict(durable_flush='unknown'),
                        dict(workloads=['unrelated']), dict(service_cleanup={}), dict(verified_rollouts=1),
                        dict(body_direct_io=False), dict(effective=dict(c['effective'], upper_direct_io=False)),
                        dict(effective=dict(c['effective'], durable_flush=False))):
            with self.subTest(changes=changes):
                row, = paired_rows([a, dict(c, **changes)])
                self.assertEqual(row['status'], 'EXCLUDED')
        self.assertFalse(paired_rows([a, dict(c, round=2)]))
        self.assertFalse(paired_rows([a, dict(c, source_split='live_llm')]))
        row, = paired_rows([a, a, c])
        self.assertIn('duplicate', row['reason'])
        self.assertTrue(all(p['status']=='PAIRED' for p in paired_rows([dict(a, status='FAIL'), a, c])))

    def test_system_pair_requires_local_reference_and_same_devices(self):
        a, c = sample(A), sample(C)
        remote = dict(a, host_id='another-host', run_id='remote', storage={'runtime': {'device': '8:2'}})
        pair, = paired_rows([remote, c])
        self.assertEqual(pair['status'], 'EXCLUDED')
        self.assertIn('hosts', pair['reason'])
        pair, = paired_rows([dict(a, storage=remote['storage']), c])
        self.assertIn('devices', pair['reason'])
        pair, = [p for p in paired_rows([remote, a, c]) if p.get('metric') == 'elapsed_ns']
        self.assertEqual(pair['reference_run'], a['run_id'])

    def test_paired_live_waits_and_verifiers_match_per_event(self):
        a, c = live(A, True), live(C, True)
        for r in (a, c):
            r['events'][0]['requested_ns'] = 4
            r['events'].append(dict(kind="MODEL_WAIT", status="PASS", event_id="e3", requested_ns=6))
        c['events'].reverse()
        self.assertTrue(all(p['status']=='PAIRED' for p in paired_rows([a, c])))
        c['events'][0]['requested_ns'], c['events'][-1]['requested_ns'] = 4, 6
        pair, = paired_rows([a, c])
        self.assertIn('per-turn wait', pair['reason'])
        c = copy.deepcopy(live(C, True))
        for i in (0, 1):
            c['terminal'][i]['task_reward'] = c['events'][i+1]['task_reward'] = 1-i
        pair, = paired_rows([live(A, True), c])
        self.assertIn('verifier', pair['reason'])

    def test_prepared_targets_require_verified_prebuilt_images(self):
        options = dict(require_prepared=True, image_cache_reused=True, prepared_cache_verified=True,
                       storage={k: {'device': '8:1'} for k in ('runtime', 'image_cache')})
        a, c = live(A, True, **options), live(C, True, **options)
        self.assertTrue(all(p['status']=='PAIRED' for p in paired_rows([a, c])))
        for key in ('image_cache_reused', 'prepared_cache_verified', 'require_prepared'):
            pair, = paired_rows([a, dict(c, **{key:False})])
            self.assertIn('prepared image', pair['reason'])

    def test_alignment_uses_milestone_and_branch(self):
        def measured(backend, label):
            return sample(backend, monitor_profile='calibrated', monitor_records=[
                dict(label=label, group_id='g', branch_id='b', generation=4,
                     calibration=dict(total_host_pfn_bytes=4096, live_vm_count=2))])
        a = measured(A, 'after_fork_ready-000002')
        c = measured(C, 'after_fork_ready-000003')
        row, = paired_rows([a, c])
        self.assertEqual(row['metric'], 'total_host_pfn_bytes')
        c['monitor_records'][0]['calibration']['live_vm_count'] = 1
        self.assertEqual(paired_rows([a, c])[0]['status'], 'EXCLUDED')
        self.assertFalse(paired_rows([a, measured(C, 'before_final_retire-000002')]))
        self.assertFalse(paired_rows([sample(A, monitor_profile='off'), sample(C, monitor_profile='off')]))

    def test_missing_cpu_and_small_sample_tails(self):
        row = flattened(sample(A, tools=[dict(result=dict(guest_tool_cpu_s=None))]))
        self.assertIsNone(row['guest_tool_cpu_s'])
        self.assertIsNone(row['tool_wall_s'])
        self.assertTrue(all(r['p99'] is None for r in aggregate_rows([row])))

    def test_sample_and_observer_counts_cannot_be_interchanged(self):
        result = dict(samples=2)
        merge_monitor(result, dict(samples=147, memory_peak_bytes=123))
        self.assertEqual(result, dict(samples=2, host_monitor_samples=147, memory_peak_bytes=123))
        case = sample(A)
        for field in ('verified_rollouts', 'completed_rollouts', 'expected_rollouts', 'run_id'):
            receipt = case.copy()
            receipt.pop(field)
            with self.assertRaises(ValueError):
                validate_receipt(case, receipt)
        with self.assertRaises(ValueError):
            validate_receipt(case, dict(case, expected_rollouts=3, completed_rollouts=3, verified_rollouts=3))

    def test_plot_groups_do_not_pool_incompatible_replays(self):
        row = flattened(sample(A))
        self.assertEqual(row['terminal_sample_policy'], 'v2')
        for field in ('think_time','cache_enabled','source_split','build_id','campaign_identity','memory_cap_gib'):
            self.assertNotEqual(series_key(row), series_key(dict(row, **{field: 'other'})))
        self.assertEqual(series_key(row), series_key(dict(row, round=2)))


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupted_receipt_and_tampered_completed_attempt(self):
        async def never(*args):
            self.fail('the completed case should not be executed')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = sample(A)
            case = {k: result[k] for k in ('backend', 'case_id', 'campaign_identity', 'build_id', 'config_id',
                                             'host_id', 'events_sha256', 'workload', 'rollout', 'verify',
                                             'source', 'cache', 'round', 'monitor_profile', *A_DEFAULTS)}
            state = dict(fingerprint=matrix_fingerprint([case], {}), cases=[case], attempts=[
                dict(case=case, status='RUNNING', attempt=1)])
            path = root / 'matrix.json'
            path.write_text(json.dumps(state))
            directory = root / 'attempt-0001'
            directory.mkdir()
            receipt = directory / 'result.json'
            receipt.write_text(json.dumps(dict(result, backend=C)))
            with self.assertRaisesRegex(ValueError, 'backend'):
                await execute_matrix([case], root, never, resume=True)
            receipt.write_text(json.dumps(result))
            recovered = await execute_matrix([case], root, never, resume=True)
            self.assertEqual(recovered['status'], 'PASS')
            updated = copy.deepcopy(recovered)
            updated['attempts'][0]['result']['events_sha256'] = 'foreign'
            path.write_text(json.dumps(updated))
            with self.assertRaisesRegex(ValueError, 'events_sha256'):
                await execute_matrix([case], root, never, resume=True)
            records, inventory = collect_records(root)
            self.assertEqual(audit_records(records, inventory)['status'], 'FAIL')
