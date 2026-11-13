"""Offline harness checks; no VM, application or performance workload is run."""
import copy
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import memory
import report
import workloads

spec = importlib.util.spec_from_file_location('agent_plan', SCRIPTS / 'run.py')
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


def timing(system='idax', repeat=1, workers=4, duration=10):
    work = dict(command_ms=duration, steps=[dict(name='read', category='read', milliseconds=duration, cpu_ms=1)])
    turn = dict(turn=1, workload=[copy.deepcopy(work) for _ in range(workers)],
        checkpoint=[dict(pause_ms=2, request_to_durable_ms=3, revisit_ms=1) for _ in range(workers)],
        next_prepare_ms=[0] * workers, group_ms=20)
    second = dict(copy.deepcopy(turn), turn=2)
    return dict(app='prettier', vms=workers, mode='timing', repeat=repeat, system=system, result='PASS',
        browse=[copy.deepcopy(work) for _ in range(workers)], turns=[turn, second],
        group_start_ms=50, active_group_ms=60,
        snapshots=[[dict(result='PASS'), dict(result='PASS')] for _ in range(workers)])


class PlanTests(unittest.TestCase):
    def test_default_plan_has_complete_pairs_and_alternates(self):
        schedule = plan.schedule(list(workloads.CASES), [1, 4], 5, 3)
        self.assertEqual(len(schedule), 96)
        self.assertEqual(sum(row['vms'] for row in schedule), 240)
        self.assertTrue(all(row['mode'] == 'timing' for row in schedule[:60]))
        self.assertTrue(all(row['mode'] == 'memory' for row in schedule[60:]))
        for first, second in zip(schedule[::2], schedule[1::2]):
            self.assertEqual({first['system'], second['system']}, {'idax', 'overlaybd'})
            self.assertEqual({k: v for k, v in first.items() if k != 'system'},
                             {k: v for k, v in second.items() if k != 'system'})
            self.assertEqual(first['system'], 'idax' if first['repeat'] % 2 else 'overlaybd')

    def test_real_edits_and_two_generations_are_declared(self):
        for app in workloads.CASES:
            manifest = workloads.workload(app)
            self.assertEqual(len(manifest['turns']), 2)
            self.assertIn(manifest['source'], manifest['turns'][1]['verify'])
            self.assertIn(manifest['example'], manifest['turns'][1]['verify'])
            self.assertTrue((workloads.FROZEN / app / 'edit.py').is_file())
            self.assertTrue(manifest['browse'][2]['command'].startswith('rg --sort path'))


class ReportTests(unittest.TestCase):
    def test_workers_are_one_repeat_and_pairs_use_matching_rounds(self):
        rows = [timing('idax', 1, duration=10), timing('overlaybd', 1, duration=20),
                timing('idax', 2, duration=20), timing('overlaybd', 2, duration=10)]
        comparisons, _ = report.aggregate(rows)
        actual = next(row for row in comparisons if row['metric'] == 'all_commands_per_worker_ms')
        self.assertEqual(actual['idax']['n'], 2)
        self.assertEqual(actual['idax']['median'], 45)
        self.assertEqual(actual['paired_difference']['median'], 0)
        self.assertEqual(actual['paired_percent']['median'], 25)

    def test_missing_duplicate_or_failed_sample_rejected(self):
        rows = [timing('idax'), timing('overlaybd')]
        p = dict(schedule=rows)
        report.validate(p, dict(status='PASS', samples=rows))
        for samples in (rows[:1], rows + rows[:1], [dict(rows[0], result='FAIL'), rows[1]]):
            with self.assertRaises(ValueError):
                report.validate(p, dict(status='PASS', samples=samples))

    def test_memory_does_not_enter_timing(self):
        row = dict(timing(), mode='memory', memory=[])
        with self.assertRaises(ValueError):
            report.validate(dict(schedule=[row]), dict(status='PASS', samples=[row]))
        self.assertNotIn('active_group_ms', report.observations(dict(row, memory=[dict(
            stage='ready', qemu_pss_bytes=1, backend_pss_bytes=2, process_pss_bytes=3,
            observed_physical_union_bytes=4, backing_outside_processes_bytes=1,
            qemu_shared_backing_bytes=0, qemu_backing_duplicate_bytes=0)])))


class MemoryTests(unittest.TestCase):
    def observe_positions(self, positions, roles):
        request = dict(processes=[dict(pid=pid, role=role) for pid, role in roles.items()],
                       backing=[str(SCRIPTS / 'memory.py')], compare_source_offsets=True)
        def pages(pid, _):
            present = set(positions.get(pid, {}).values()) or {99}
            return present, present, 0
        with patch.object(memory, 'descendants', side_effect=lambda pid: {pid}), \
             patch.object(memory, 'smaps', return_value={'Pss': memory.PAGE, 'KSM': 0}), \
             patch.object(memory, 'process_pages', side_effect=pages), \
             patch.object(memory, 'resident_file', return_value=set()), \
             patch.object(memory, 'backing_positions', side_effect=lambda pid, _: positions.get(pid, {})):
            return memory.observe(request)

    def test_source_offsets_require_exactly_two_qemus(self):
        for roles in ({}, {1: 'qemu'}, {1: 'qemu', 2: 'backend'},
                      {1: 'qemu', 2: 'qemu', 3: 'qemu'}):
            with self.subTest(roles=roles), self.assertRaisesRegex(ValueError, 'exactly two QEMUs'):
                self.observe_positions({}, roles)

    def test_equal_pfn_sets_do_not_hide_swapped_source_offsets(self):
        page = memory.PAGE
        positions = {
            1: {(7, 11, 0): 101, (7, 11, page): 102, (7, 11, 2*page): 103},
            2: {(7, 11, 0): 102, (7, 11, page): 101, (7, 11, 2*page): 103},
        }
        result = self.observe_positions(positions, {1: 'qemu', 2: 'qemu', 3: 'backend'})
        self.assertEqual(result['qemu_shared_backing_bytes'], 3*page)
        self.assertEqual(result['source_offset_comparison'],
                         dict(common_bytes=3*page, equal_pfn_bytes=page, different_pfn_bytes=2*page))

    def test_source_comparison_matches_device_inode_and_offset(self):
        page = memory.PAGE
        positions = {
            1: {(7, 11, 0): 101, (7, 11, page): 102, (7, 12, 0): 103, (7, 11, 2*page): 104},
            2: {(7, 11, 0): 101, (8, 11, page): 102, (7, 13, 0): 103, (7, 11, 3*page): 104},
        }
        result = self.observe_positions(positions, {1: 'qemu', 2: 'qemu'})
        self.assertEqual(result['qemu_shared_backing_bytes'], 4*page)
        self.assertEqual(result['source_offset_comparison'],
                         dict(common_bytes=page, equal_pfn_bytes=page, different_pfn_bytes=0))

    def test_process_and_backing_pages_are_deduplicated(self):
        path = SCRIPTS / 'memory.py'
        request = dict(processes=[dict(pid=1, role='qemu'), dict(pid=2, role='qemu'), dict(pid=3, role='backend')],
                       backing=[str(path), str(path)])
        pages = {1: ({1, 2, 3}, {2, 3}, 0), 2: ({2, 3, 4}, {2, 3}, 0), 3: ({3, 5}, {3}, 0)}
        with patch.object(memory, 'descendants', side_effect=lambda pid: {pid}), \
             patch.object(memory, 'smaps', return_value={'Pss': 4096, 'KSM': 0}), \
             patch.object(memory, 'process_pages', side_effect=lambda pid, _: pages[pid]), \
             patch.object(memory, 'resident_file', return_value={2, 3, 6}):
            result = memory.observe(request)
        self.assertEqual(len(result['files']), 1)
        self.assertEqual(result['process_pss_bytes'], 3 * 4096)
        self.assertEqual(result['observed_physical_union_bytes'], 6 * 4096)
        self.assertEqual(result['backing_outside_processes_bytes'], 4096)
        self.assertEqual(result['qemu_shared_backing_bytes'], 2 * 4096)
        self.assertEqual(result['qemu_backing_duplicate_bytes'], 2 * 4096)


class CleanupTests(unittest.TestCase):
    def test_e2_guest_start_failure_preserves_logs_and_closes_backend(self):
        import native_e2
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, output = root / 'work', root / 'output'
            output.mkdir()
            backend = Mock()
            def start_guest(path, *_args, **_kwargs):
                path.mkdir()
                (path / 'main.log').write_text('guest mount failed\n')
                raise RuntimeError('guest startup failed')
            args = SimpleNamespace(profile='basic', mount_options='noatime', semantics_only=True)
            with patch.object(native_e2, 'Native', return_value=backend), \
                 patch.object(native_e2, 'Guest', side_effect=start_guest), \
                 patch.object(native_e2, 'run', side_effect=lambda *command: shutil.rmtree(command[-1])):
                with self.assertRaisesRegex(RuntimeError, 'guest startup failed'):
                    native_e2.one(work, output, root / 'raw', root / 'packed', 'native', 1, args)
            backend.close.assert_called_once()
            self.assertFalse(work.exists())
            self.assertEqual((output / 'error-pair-1-native-vm-main.log').read_text(), 'guest mount failed\n')
            self.assertEqual(json.loads((output / 'pair-1-native-cleanup.json').read_text()),
                             dict(runtime_removed=True, errors=[]))

    def test_e2_close_failure_does_not_skip_backend_cleanup_or_hide_probe_error(self):
        import native_e2
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, output = root / 'work', root / 'output'
            output.mkdir()
            backend, guest = Mock(), Mock()
            guest.call.side_effect = RuntimeError('probe failed')
            guest.close.side_effect = RuntimeError('guest close failed')
            args = SimpleNamespace(profile='basic', mount_options='noatime', semantics_only=False, diagnostic=False)
            with patch.object(native_e2, 'Native', return_value=backend), \
                 patch.object(native_e2, 'Guest', return_value=guest), \
                 patch.object(native_e2, 'install', return_value=dict(shared_pages=16384, private_pages=0)), \
                 patch.object(native_e2, 'run', side_effect=lambda *command: shutil.rmtree(command[-1])):
                with self.assertRaisesRegex(RuntimeError, 'probe failed'):
                    native_e2.one(work, output, root / 'raw', root / 'packed', 'native', 1, args)
            guest.close.assert_called_once()
            backend.close.assert_called_once()
            self.assertFalse(work.exists())
            cleanup = json.loads((output / 'pair-1-native-cleanup.json').read_text())
            self.assertTrue(cleanup['runtime_removed'])
            self.assertEqual(cleanup['errors'],
                             [dict(stage='guest 0', type='RuntimeError', error='guest close failed')])

    def test_backend_failure_still_releases_pools(self):
        import session
        with tempfile.TemporaryDirectory() as directory:
            item = session.Session.__new__(session.Session)
            item.work = Path(directory)
            item.vm = item.channel = None
            item.backend = Mock()
            item.backend.close.side_effect = RuntimeError('backend close failed')
            pool = Mock()
            pool.path.exists.return_value = False
            item.pools, item.retained = [pool], []
            result = item.close()
            self.assertEqual(result['result'], 'FAIL')
            self.assertEqual(result['errors'], ['backend close failed'])
            pool.close.assert_called_once()


class ProbeDiagnosticsTests(unittest.TestCase):
    def test_host_samples_before_each_resume_and_records_counter_deltas(self):
        import native_e2
        guest = Mock()
        guest.vm.process.pid = 1234
        events = []
        replies = iter([dict(stage='READY'), dict(stage='FIRST_DONE'), dict(bytes_ok=True)])
        counters = iter([dict(minor_faults=100, major_faults=2, user_ticks=10, system_ticks=20),
                         dict(minor_faults=119, major_faults=3, user_ticks=12, system_ticks=23)])
        def receive(name):
            events.append(('receive', name))
            return next(replies)
        def sample(pid):
            self.assertEqual(pid, 1234)
            events.append(('sample', pid))
            return next(counters)
        guest.channel.receive.side_effect = receive
        guest.channel.send.side_effect = lambda name, value: events.append(('send', name, value))
        with patch.object(native_e2, 'qemu_counters', side_effect=sample), \
             patch.object(native_e2.os, 'sysconf', return_value=100):
            row = native_e2.probe(guest, 'plain', 'plain', False, True)
        self.assertEqual(row['host_first_delta'], dict(minor_faults=19, major_faults=1,
            user_ticks=2, system_ticks=3, qemu_pid=1234, clock_ticks_per_second=100,
            user_cpu_ns=20_000_000, system_cpu_ns=30_000_000, cpu_ns=50_000_000))
        self.assertEqual(events, [
            ('send', 'COMMAND', dict(operation='probe', host_diagnostic=True, file='plain',
                                     mode='plain', native=False, diagnostic=True)),
            ('receive', 'PROBE_STAGE'), ('sample', 1234),
            ('send', 'PROBE_CONTINUE', dict(stage='READY')),
            ('receive', 'PROBE_STAGE'), ('sample', 1234),
            ('send', 'PROBE_CONTINUE', dict(stage='FIRST_DONE')),
            ('receive', 'RESULT')])

    def test_default_and_semantics_probe_do_not_sample_host(self):
        import native_e2
        with patch.object(native_e2, 'qemu_counters') as counters:
            for mode, diagnostic in [('plain', False), ('semantics', True)]:
                guest = Mock()
                self.assertIs(native_e2.probe(guest, mode, mode, True, diagnostic), guest.call.return_value)
                guest.channel.send.assert_not_called()
            counters.assert_not_called()

    def test_guest_handshake_returns_only_final_json(self):
        import native_e2  # Makes the shared channel module available outside the guest.
        import native_e2_guest
        channel = Mock()
        channel.receive.side_effect = [dict(stage='READY'), dict(stage='FIRST_DONE')]
        program = ('import sys\n'
                   'for stage in ("READY", "FIRST_DONE"):\n'
                   '    print(stage, flush=True)\n'
                   '    assert sys.stdin.readline() == "CONTINUE\\n"\n'
                   'print(\'{"bytes_ok":true}\')\n')
        result = native_e2_guest.diagnostic_probe([sys.executable, '-c', program], None, channel)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), dict(bytes_ok=True))
        self.assertEqual([call.args for call in channel.send.call_args_list],
                         [('PROBE_STAGE', dict(stage='READY')), ('PROBE_STAGE', dict(stage='FIRST_DONE'))])

    def test_guest_rejects_bad_marker_and_reaps_waiting_probe(self):
        import native_e2
        import native_e2_guest
        program = 'import sys; print("WRONG", flush=True); sys.stdin.read()'
        with self.assertRaisesRegex(RuntimeError, 'expected_stage.*READY'):
            native_e2_guest.diagnostic_probe([sys.executable, '-c', program], None, Mock())


if __name__ == '__main__':
    unittest.main()
