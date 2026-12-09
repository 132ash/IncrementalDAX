"""Repository gates against small temporary Git trees, without platform services."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from check_repo_hygiene import inspect_repository


class RepoHygieneTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)

    def write(self, filename, text):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def stage(self):
        subprocess.run(['git', '-C', str(self.root), 'add', '.'], check=True)

    def test_ordinary_subdirectory_checks_only_its_own_parent_index_entries(self):
        self.write('unrelated/large.txt','x'*(1024*1024+1))
        self.write('evaluation/platform/scripts/entry.py','from helper import value\n')
        helper=self.write('evaluation/platform/scripts/helper.py','value=1\n')
        self.stage();nested=self.root/'evaluation/platform'
        report=inspect_repository(nested)
        self.assertEqual(report['status'],'PASS',report['errors'])
        self.assertEqual(report['tracked_files_checked'],2)
        helper.unlink()
        self.assertTrue(any('missing local import: helper' in e for e in inspect_repository(nested)['errors']))

    def test_valid_dependencies_and_cli_reachability(self):
        self.write('scripts/entry.py', "from helper import value\nif __name__ == '__main__': print(value)\n")
        self.write('scripts/helper.py', 'value = 1\n')
        self.write('scripts/unused.py', 'value = 2\n')
        self.stage()
        report = inspect_repository(self.root)
        self.assertEqual(report['status'], 'PASS', report['errors'])
        self.assertEqual(report['script_count'], 3)
        self.assertEqual(report['isolated_scripts'], ['scripts/unused.py'])

    def test_missing_import_rejected_even_when_deleted_file_is_staged(self):
        self.write('scripts/entry.py', 'from missing_local import value\n')
        target = self.write('scripts/missing_local.py', 'value = 1\n')
        self.stage()
        target.unlink()
        report = inspect_repository(self.root)
        self.assertEqual(report['status'], 'FAIL')
        self.assertTrue(any('missing local import: missing_local' in e for e in report['errors']))
        self.stage()
        report = inspect_repository(self.root)
        self.assertTrue(any('unresolved import: missing_local' in e for e in report['errors']))

    def test_syntax_error_rejected(self):
        self.write('scripts/broken.py', 'def broken(:\n')
        self.stage()
        self.assertTrue(any('syntax error' in e for e in inspect_repository(self.root)['errors']))

    def test_literal_source_path_and_copy_loop_rejected(self):
        self.write('scripts/entry.py', "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
                   "source = ROOT / 'scripts' / 'absent.py'\n"
                   "for name in ('also_absent.py',):\n    print(ROOT / 'scripts' / name)\n")
        self.stage()
        errors = '\n'.join(inspect_repository(self.root)['errors'])
        self.assertIn('missing local source: scripts/absent.py', errors)
        self.assertIn('missing local source: scripts/also_absent.py', errors)

    def test_guest_and_upstream_filenames_are_not_local_source_paths(self):
        self.write('scripts/entry.py', "from pathlib import Path\nguest = '/workspace/generated.py'\n"
                   "upstream = Path('/tmp/upstream') / 'scripts' / 'proxy.py'\n")
        self.stage()
        self.assertEqual(inspect_repository(self.root)['status'], 'PASS')

    def test_legacy_names_in_all_maintained_directories_rejected(self):
        for name in ('scripts/run_exp1.py', 'configs/exp2-task.json', 'backend/trenvx/adapter.py', 'patches/trenvx-old.patch'):
            self.write(name, '{}\n' if name.endswith('.json') else '# historical\n')
        self.stage()
        report = inspect_repository(self.root)
        self.assertEqual(len([e for e in report['errors'] if 'legacy file:' in e]), 4)

    def test_oversized_index_blob_rejected_even_after_working_copy_shrinks(self):
        path = self.write('docs/evidence.svg', 'x' * (1024 * 1024 + 1))
        self.stage()
        path.write_text('small\n')
        report = inspect_repository(self.root)
        self.assertTrue(any('oversized non-code file: docs/evidence.svg' in e for e in report['errors']))

    def test_count_includes_nested_scripts_and_warns_without_masking_errors(self):
        self.write('scripts/package/nested.py', 'value = 1\n')
        self.write('scripts/entry.py', 'value = 1\n')
        self.stage()
        report = inspect_repository(self.root, script_target=1, script_ceiling=1)
        self.assertEqual(report['script_count'], 2)
        self.assertEqual(report['status'], 'PASS')
        self.assertTrue(any('development ceiling' in w for w in report['warnings']))


if __name__ == '__main__':
    unittest.main()
