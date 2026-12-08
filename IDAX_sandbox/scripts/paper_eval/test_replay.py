#!/usr/bin/env python3
"""Check the paper-only pipe adapter preserves output and real failures."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('replay', Path(__file__).resolve().parents[2] / 'src/measure/agent_replay.py')
replay = importlib.util.module_from_spec(spec); spec.loader.exec_module(replay)


class PipelineTests(unittest.TestCase):
    def run_command(self, command):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'env'; path.write_text(replay.PIPE_ENV)
            return subprocess.run(['bash', '-o', 'pipefail', '-c', command],
                                  env=dict(os.environ, BASH_ENV=str(path)), capture_output=True, timeout=10)

    def test_large_bounded_producer_completes(self):
        for _ in range(5):
            result = self.run_command("python3 -c 'print(\"line\\n\"*100000, end=\"\")' | head -20")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b'line\n' * 20)
            self.assertEqual(result.stderr, b'')

    def test_producer_failure_survives(self):
        result = self.run_command("(printf 'line\\n'; exit 7) | head -1")
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b'line\n')

    def test_reader_failure_survives(self):
        self.assertNotEqual(self.run_command("printf 'line\\n' | head --invalid-option").returncode, 0)

    def test_file_reader_is_unchanged(self):
        result = self.run_command('head -c 4 /etc/hostname')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, Path('/etc/hostname').read_bytes()[:4])


if __name__ == '__main__':
    unittest.main()
