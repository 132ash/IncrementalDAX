"""Report dispatch regressions using saved receipts and mocked collectors."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
import platform_tasks as platform


class ConsolidatedReportTests(unittest.TestCase):
    def test_shared_file_reports_keep_original_path_timing_and_artifact_links(self):
        cleanup = {key: True for key in (
            'owned_container_removed', 'mount_and_loop_removed',
            'successful_fixture_removed', 'original_firecracker_identities_unchanged',
            'original_service_unchanged')}
        for schedule in ('grpo', 'bpo'):
            with self.subTest(schedule=schedule), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                workflow = root/'.artifacts/workflow'
                child = root/'.artifacts/storage'
                raw = child/'prettier6604'
                output = root/'.artifacts/report'
                workflow.mkdir(parents=True)
                raw.mkdir(parents=True)
                cfg = dict(backend='agentenv', task_id='prettier__prettier-6604',
                           rollout=schedule, light_monitor=True,
                           host_file_monitor=True, host_shared_files=True)
                fixtures = {
                    workflow/'effective-config.json': cfg,
                    workflow/'result.json': dict(status='PASS', storage_result_dir=str(child)),
                    child/'result.json': dict(status='PASS', cleanup=cleanup),
                    raw/'runtime-monitor.json': dict(profile='light'),
                    raw/'result.json': dict(status='PASS', official_task_status='FAIL'),
                }
                for path, value in fixtures.items():
                    path.write_text(json.dumps(value))
                host = dict(file_peak_bytes=5, scope='owned', primary_metric='memory.current',
                            current_peak_bytes=8,
                            current=dict(before_guest_bytes=1, after_service_ready_peak_increase_bytes=7))
                shared = dict(original_paths_elapsed_ns=123456, query_elapsed_ns=789,
                              scope='Selected shared files; query remains inside rollout time')

                def save_shared_report(source, destination):
                    destination.mkdir()
                    (destination/'summary.json').write_text(json.dumps(shared))
                    (destination/'REPORT.md').write_text('Saved shared-file observations\n')
                    return shared

                with patch.object(platform, 'ROOT', root), \
                        patch('report_task_overview.write_report', return_value=dict(task_id=cfg['task_id'])), \
                        patch('report_host_file.report', return_value=host), \
                        patch('host_rollout_shared.report', side_effect=save_shared_report) as report:
                    self.assertEqual(platform.report(workflow, output), output)

                report.assert_called_once_with(raw, output/'shared-files')
                saved = json.loads((output/'summary.json').read_text())['shared_files']
                self.assertEqual(saved, dict(shared, report='shared-files/REPORT.md',
                                            summary='shared-files/summary.json', rollout_includes_query=True))
                self.assertTrue((output/saved['report']).is_file())
                self.assertEqual(json.loads((output/saved['summary']).read_text()), shared)
                result = json.loads((output/'result.json').read_text())
                self.assertEqual(result['status'], 'PASS')
                self.assertEqual(result['rollout'], schedule)
                self.assertEqual(result['official_task_status'], 'FAIL')
                self.assertEqual(result['cleanup'], cleanup)


if __name__ == '__main__':
    unittest.main()
