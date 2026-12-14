import copy
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.rollout.vm.upstream_io import install_launcher, verify_daemon


class UpstreamIOTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name).resolve()
        self.output = root / 'long service path'
        alias = root / 'short'
        directory = self.output / 'service/overlaybd'
        directory.mkdir(parents=True)
        alias.symlink_to(self.output)
        self.root = directory / 'overlaybd-global.json'
        self.config = {'ioEngine': 0, 'cacheConfig': {'cacheDir': 'unchanged'}}
        self.root.write_text(json.dumps(self.config))
        self.root.chmod(0o600)
        self.others = [directory / (name + '-overlaybd-global.json')
                       for name in ('resize', 'mem', 'convert')]
        for path in self.others:
            path.write_text(json.dumps(self.config))
            path.chmod(0o600)
        service = self.output / 'service.toml'
        service.touch()
        self.binary = root / 'uvm-ublk-daemon'
        self.binary.write_text('#!/usr/bin/python3 -IS\nimport json, sys\nprint(json.dumps(sys.argv))\n')
        self.binary.chmod(0o700)
        self.args = [str(self.binary), '--socket-path', str(alias / 'sockets/ublk-daemon.sock'),
                     '--global-config', str(alias / 'service/overlaybd' / self.root.name),
                     '--resize-global-config', str(alias / 'service/overlaybd' / self.others[0].name),
                     '--config', str(service), '--metrics-listen-addr', '']
        config = {'ublk': {'daemon_binary_path': str(self.binary), 'overlaybd': {'download_enable': False}}}
        before = copy.deepcopy(config)
        install_launcher(config, self.output)
        self.launcher = Path(config['ublk']['daemon_binary_path'])
        before['ublk']['daemon_binary_path'] = str(self.launcher)
        self.assertEqual(config, before)

    def launch(self, args):
        return subprocess.run([self.launcher, *args[1:]], capture_output=True, text=True)

    def test_root_only_preserves_original_daemon_arguments(self):
        self.assertEqual(stat.S_IMODE(self.launcher.stat().st_mode), 0o700)
        self.assertEqual(verify_daemon(self.args, self.output, False), 0)
        original = self.root.stat().st_ino
        result = self.launch(self.args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.args)
        self.assertNotEqual(self.root.stat().st_ino, original)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.root.read_text()), dict(self.config, ioEngine=2))
        for path in self.others:
            self.assertEqual(path.read_text(), json.dumps(self.config))
        self.assertEqual(verify_daemon(self.args, self.output, True), 2)
        with self.assertRaises(ValueError):
            verify_daemon(self.args, self.output, False)
        self.assertNotEqual(self.launch(self.args).returncode, 0)

    def test_rejects_wrong_paths_and_duplicate_or_missing_options(self):
        for args in (self.args + ['--global-config', 'private-string'],
                     self.args + ['--global-config=private-string'],
                     self.args[:3] + self.args[5:],
                     self.args[:4] + [str(self.others[1])] + self.args[5:],
                     self.args[:6] + [str(self.root)] + self.args[7:],
                     self.args[:8] + [str(self.root)] + self.args[9:]):
            with self.assertRaises(ValueError):
                verify_daemon(args, self.output, False)
            result = self.launch(args)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, '')
            self.assertNotIn('private-string', result.stderr)
        self.assertEqual(json.loads(self.root.read_text()), self.config)

    def test_rejects_nonprivate_invalid_and_redirected_root(self):
        self.root.chmod(0o644)
        with self.assertRaises(ValueError):
            verify_daemon(self.args, self.output, False)
        self.root.chmod(0o600)
        for value in (False, 0.0, 1, None):
            self.root.write_text(json.dumps({'ioEngine': value}))
            with self.assertRaises(ValueError):
                verify_daemon(self.args, self.output, False)
        self.root.unlink()
        self.root.symlink_to(self.others[0])
        self.assertNotEqual(self.launch(self.args).returncode, 0)
        self.assertEqual(json.loads(self.others[0].read_text()), self.config)
