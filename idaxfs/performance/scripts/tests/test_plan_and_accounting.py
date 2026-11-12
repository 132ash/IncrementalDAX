"""Offline harness checks; no VM, application or performance workload is run."""
import copy
import importlib.util
from pathlib import Path
import sys
import tempfile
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


if __name__ == '__main__':
    unittest.main()
