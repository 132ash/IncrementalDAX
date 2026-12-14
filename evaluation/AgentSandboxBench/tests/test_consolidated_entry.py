"""Offline execution coverage for retained dispatch and owned cleanup boundaries."""
import ast
from contextlib import ExitStack, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import platform_tasks
import run_prettier6604 as backbone
import run_prettier6604_grpo as schedules
import run_xarray6992 as python_task
import validate_isolated_agentenv as native


class CleanupTests(unittest.TestCase):
    def cleanup_tail(self):
        """Execute the actual finally tail, without Docker, mounts or loop devices."""
        tree = ast.parse((ROOT / 'scripts/validate_isolated_agentenv.py').read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            for index, statement in enumerate(node.body):
                if (isinstance(statement, ast.If) and isinstance(statement.test, ast.Name)
                        and statement.test.id == 'mounted'
                        and any(isinstance(item, ast.Constant) and item.value == 'unmount-own-volume'
                                for item in ast.walk(statement))):
                    tail = ast.Try(body=copy.deepcopy(node.body[index:]),
                                   handlers=copy.deepcopy(node.handlers), orelse=[], finalbody=[])
                    module = ast.fix_missing_locations(ast.Module(body=[tail], type_ignores=[]))
                    return compile(module, '<actual owned volume cleanup>', 'exec')
        self.fail('owned mounted volume cleanup is missing')

    def run_cleanup(self, success, *, unmount_fails=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mount, out, image = root / 'mount', root / 'out', root / 'volume.ext4'
            mount.mkdir(); out.mkdir(); image.write_bytes(b'owned temporary image')
            outputs = ('prettier6604', 'python-backbone', 'external-workload',
                       'density', 'runtime-report', 'report', 'external-creation')
            for name in (*outputs, 'density-guest-1'):
                directory = mount / 'controller' / name
                directory.mkdir(parents=True)
                (directory / 'result.json').write_text(json.dumps({'task': name, 'status': 'PASS' if success else 'FAIL'}))
            samples = [dict(volume_used_bytes=100, host_available_bytes=900),
                       dict(volume_used_bytes=200, host_available_bytes=800)]
            (mount / 'controller/disk-samples.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in samples))
            credentials = mount / 'controller/config/aenv/credentials'
            credentials.parent.mkdir(parents=True)
            credentials.write_text('synthetic-test-credential')
            (mount / 'cleanup-reserve').write_bytes(b'reserve')
            logs = mount / 'env/logs'; logs.mkdir(parents=True)
            (logs / 'serial.log').write_text('owned guest output')
            events = []
            namespace = dict(mounted=True, mount=mount, out=out, image=image,
                             device='/dev/loop-test', readonly_mounted=False, readonly_device=None,
                             density={'task': 'prettier6604'}, success=success, receipt={}, cleanup={},
                             args=SimpleNamespace(experiment_memory_standard=False),
                             json=json, shutil=shutil, finish_fixture=native.finish_fixture)

            def call(label, argv, timeout=None):
                events.append(label)
                if label == 'unmount-own-volume':
                    self.assertFalse(credentials.exists())
                    self.assertFalse((mount / 'cleanup-reserve').exists())
                    for name in outputs:
                        self.assertTrue((out / name / 'result.json').is_file(), name)
                    self.assertTrue((out / 'density/density-guest-1/result.json').is_file())
                    self.assertTrue((out / 'service-logs/serial.log').is_file())
                    self.assertTrue((out / 'disk-samples.jsonl').is_file())
                    if unmount_fails:
                        raise RuntimeError('synthetic unmount failure')
                elif label == 'verify-own-loop':
                    return '/dev/loop-test: owned image'
                elif label == 'detach-own-loop':
                    self.assertFalse(namespace['mounted'])
                    self.assertLess(events.index('unmount-own-volume'), events.index(label))
                elif label != 'remaining-own-loops':
                    self.fail('unexpected cleanup action: ' + label)
                return ''

            namespace['call'] = call
            exec(self.cleanup_tail(), namespace)
            self.assertEqual(namespace['receipt']['disk_sample_count'], 2)
            self.assertEqual(namespace['receipt']['observed_volume_used_peak_bytes'], 200)
            self.assertEqual(namespace['receipt']['observed_host_available_min_bytes'], 800)
            if unmount_fails:
                self.assertFalse(namespace['success'])
                self.assertIn('synthetic unmount failure', namespace['cleanup']['error'])
                self.assertNotIn('detach-own-loop', events)
                self.assertNotIn('mount_and_loop_removed', namespace['cleanup'])
                self.assertTrue(image.is_file())
            else:
                self.assertFalse(namespace['mounted'])
                self.assertIsNone(namespace['device'])
                self.assertTrue(namespace['cleanup']['mount_and_loop_removed'])
                self.assertEqual(image.exists(), not success)
                self.assertTrue(namespace['cleanup']['successful_fixture_removed' if success else 'failed_fixture_retained'])

    def test_success_and_failed_tasks_archive_before_unmount_and_detach(self):
        for success in (True, False):
            with self.subTest(success=success):
                self.run_cleanup(success)

    def test_failed_unmount_never_detaches_loop_or_claims_cleanup_success(self):
        self.run_cleanup(True, unmount_fails=True)


class RetainedEntryTests(unittest.TestCase):
    @staticmethod
    def rollouts():
        prefix = ['read_repo', 'read_typescript']
        values = {'backbone': prefix + ['core_patch', 'core_verify', 'backbone_finish']}
        values.update({f'early_{i}': prefix + [f'early_{i}_inspect', f'early_{i}_patch', f'early_{i}_finish'] for i in range(1, 4)})
        values.update({f'late_{i}': prefix + ['core_patch', 'core_verify', f'late_{i}_finish'] for i in range(1, 4)})
        return values

    def schedule_args(self, root, schedule='grpo', **kwargs):
        return SimpleNamespace(frozen_export=root / 'frozen', official_task=root / 'task.json',
                               expected_official_audit=root / 'reference.json', role=None,
                               schedule=schedule, check_only=True, output=root / 'must-not-exist', **kwargs)

    def test_three_schedules_and_light_variants_reach_actual_check_only(self):
        cases = [('grpo', {}), ('bpo', {}), ('tvcache', {}),
                 ('grpo', {'light_monitor': True}), ('bpo', {'light_monitor': True}),
                 ('grpo', {'monitor_mode': 'off'})]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = dict(task_id='prettier__prettier-6604', base_commit='pinned-base')
            task = dict(instance_id=cfg['task_id'], base_commit=cfg['base_commit'], F2P=['a'], P2P=['b'])
            rollouts = self.rollouts()
            fixture = (cfg, root / 'frozen', 'frozen patch', {}, rollouts, {})
            for schedule, options in cases:
                with self.subTest(schedule=schedule, options=options), ExitStack() as stack:
                    stack.enter_context(patch.dict(os.environ, {}, clear=True))
                    stack.enter_context(patch.object(schedules, 'validated_export', return_value=fixture))
                    stack.enter_context(patch.object(schedules, 'load', return_value=task))
                    stack.enter_context(patch.object(schedules, 'reference', return_value=task))
                    process = stack.enter_context(patch.object(schedules.subprocess, 'run', side_effect=AssertionError('check-only started a process')))
                    output = stack.enter_context(redirect_stdout(io.StringIO()))
                    args = self.schedule_args(root, schedule, **options)
                    self.assertEqual(schedules.run(args), 0)
                    self.assertIn('status=VALIDATED schedule=' + schedule, output.getvalue())
                    self.assertIn('roles=' + ','.join(rollouts), output.getvalue())
                    self.assertFalse(args.output.exists())
                    process.assert_not_called()

    def test_single_swe_light_paths_keep_pinned_replay_policies(self):
        import xarray6992_inputs
        import sphinx7590_inputs
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, profile, task_id, extra in (
                    ('xarray6992', xarray6992_inputs, 'pydata__xarray-6992', {'diagnostic_continuation': True}),
                    ('sphinx7590', sphinx7590_inputs, 'sphinx-doc__sphinx-7590',
                     {'sphinx_pipeline_diagnostic': True, 'sphinx_pipeline_policy_version': 2})):
                cfg = dict(task_id=task_id, path=['frozen'], frozen_shell_environment={'PATH': python_task.SHELL_PATH})
                args = SimpleNamespace(inputs=root, task_profile=name, persistent_sampling=True,
                                       light_monitor=True, endpoint_metrics=True, check_only=True,
                                       output=root / 'must-not-exist', **extra)
                with self.subTest(profile=name), patch.object(profile, 'validate', return_value=(cfg, root, {}, {})), \
                        patch.object(python_task.subprocess, 'run', side_effect=AssertionError('check-only started a process')), \
                        redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(python_task.run(args), 0)
                    self.assertIn('status=VALIDATED task=' + task_id, output.getvalue())
                    self.assertFalse(args.output.exists())
            cfg = dict(task_id='prettier__prettier-6604', base_commit='pinned', path=['frozen'])
            task = dict(instance_id=cfg['task_id'], base_commit='pinned')
            args = SimpleNamespace(official_task=root / 'task.json', expected_official_audit=None,
                                   check_only=True, light_monitor=True, damon_observe=True, damon_disable=True)
            with patch.object(backbone, 'validate', return_value=(cfg, root, 'patch')), \
                    patch.object(backbone, 'load', return_value=task), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(backbone.run(args), 0)
                self.assertIn('status=VALIDATED task=prettier6604', output.getvalue())

    def test_retired_modes_fail_before_input_or_runtime_side_effects(self):
        groups = (
            (backbone, ('physical_cache_after', 'live_cache', 'live_cache_lower')),
            (python_task, ('physical_cache_after', 'live_cache', 'cache_baseline', 'cache_target_mib', 'diagnostic_only')),
            (schedules, ('snapshot_cache_pair', 'snapshot_provider_cache', 'snapshot_bpf_batch',
                         'snapshot_cache_sampling', 'snapshot_guest_cache_policy', 'snapshot_cache_target_mib',
                         'retain_capacity_checkpoint', 'reuse_capacity_checkpoint', 'capacity_checkpoint_recovery',
                         'snapshot_damon_before_checkpoint', 'shared_cache', 'bpo_checkpoint_window')),
        )
        for module, names in groups:
            for name in names:
                with self.subTest(module=module.__name__, option=name), \
                        patch.object(module.subprocess, 'run', side_effect=AssertionError('retired mode started a process')):
                    with self.assertRaisesRegex(ValueError, 'retired'):
                        module.run(SimpleNamespace(**{name: True}))
        with patch.dict(os.environ, {'ASB_GRPO_COLD_ACTIONS': 'on'}):
            with self.assertRaisesRegex(ValueError, 'retired'):
                schedules.run(SimpleNamespace())
        for options in ({}, {'exp1_light': True}, {'snapshot_provider_binary': Path('/unused')},
                        {'python_cache_smoke': True}, {'external_delete_trace': True}):
            with self.subTest(native=options), patch.object(native.os, 'umask', side_effect=AssertionError('invalid native mode reached setup')):
                with self.assertRaises(ValueError):
                    native.main(SimpleNamespace(**options))

    def test_platform_retired_modes_fail_before_config_and_process_work(self):
        for field in ('tool_capture', 'durable_phase', 'bundle', 'agent_config', 'task_config', 'replay_source', 'physical_after'):
            for entry in (platform_tasks.commands, platform_tasks.preflight, platform_tasks.run):
                if entry is platform_tasks.run and field in ('durable_phase', 'bundle'):
                    continue
                with self.subTest(field=field, entry=entry.__name__), \
                        patch.object(platform_tasks.subprocess, 'run', side_effect=AssertionError('retired mode started a process')):
                    positional = ({}, Path('/unused')) if entry is platform_tasks.commands else ({},)
                    with self.assertRaisesRegex(ValueError, 'frozen workload replay'):
                        entry(*positional, **{field: True})


if __name__ == '__main__':
    unittest.main()
