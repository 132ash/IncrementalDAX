"""Verify upstream launch options and real root and RAM file descriptors."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import copy
import json
import os
import stat
import subprocess
import tempfile
import unittest

import pytest

from evaluation.workloads.runner.backends import AHEAD_BUILD, IDAX, SPARSE_BUILD, UPSTREAM, get_profile
from evaluation.workloads.runner.vm.host_source import ram_policy
from evaluation.workloads.runner.vm.root_io import check_root_io, descriptors, payloads
from evaluation.workloads.runner.vm.upstream_io import install_launcher, verify_daemon, verify_ram_daemon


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

    def prepare_ram(self):
        home = Path(self.args[4]).parents[1]
        (self.output / 'service.toml').write_text(
            f'home_path = {json.dumps(str(home))}\n[ublk.overlaybd]\nbody_direct_io = true\n[memory_snapshot]\n')
        self.root.write_text(json.dumps(dict(self.config, ioEngine=2)))
        self.memory = self.others[1]
        self.ram_config = dict(ioEngine=2, cacheConfig=dict(cacheDir=str(self.output / 'service/image-cache/memory-blocks')),
                               credentialFilePath='private-string')
        self.memory.write_text(json.dumps(self.ram_config))
        config = {'ublk': {'daemon_binary_path': str(self.binary)}}
        install_launcher(config, self.output, ram=True)
        self.launcher = Path(config['ublk']['daemon_binary_path'])

    def test_only_ram_lowers_change_for_integrated_daemon(self):
        self.prepare_ram()
        self.assertEqual(verify_ram_daemon(self.args, self.output, 'direct'),
                         dict(root_io_engine=2, ram_io_engine=2, ram_lower='direct'))
        saved = {p: (p.stat().st_ino, p.read_bytes()) for p in (self.root, *self.others) if p != self.memory}
        original = self.memory.stat().st_ino
        result = self.launch(self.args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.args)
        self.assertNotEqual(self.memory.stat().st_ino, original)
        self.assertEqual(stat.S_IMODE(self.memory.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.memory.read_bytes()), dict(self.ram_config, ioEngine=0))
        self.assertEqual(saved, {p: (p.stat().st_ino, p.read_bytes()) for p in saved})
        self.assertEqual(verify_ram_daemon(self.args, self.output, 'buffered'),
                         dict(root_io_engine=2, ram_io_engine=0, ram_lower='buffered'))
        with self.assertRaises(ValueError):
            verify_ram_daemon(self.args, self.output, 'direct')
        self.assertNotEqual(self.launch(self.args).returncode, 0)

    def test_rejects_unsafe_ram_config_or_wrong_root_without_publishing(self):
        self.prepare_ram()
        initial = self.memory.read_bytes()
        self.root.write_text(json.dumps(self.config))
        self.assertNotEqual(self.launch(self.args).returncode, 0)
        self.assertEqual(self.memory.read_bytes(), initial)
        self.root.write_text(json.dumps(dict(self.config, ioEngine=2)))
        self.memory.chmod(0o644)
        self.assertNotEqual(self.launch(self.args).returncode, 0)
        self.memory.chmod(0o600)
        self.memory.unlink()
        self.memory.symlink_to(self.root)
        with self.assertRaises(ValueError):
            verify_ram_daemon(self.args, self.output, 'direct')
        self.memory.unlink()
        self.memory.write_bytes(initial)
        self.memory.chmod(0o600)
        with (self.output / 'service.toml').open('a') as stream:
            stream.write('overlaybd_global_config_path = "private-string"\n')
        result = self.launch(self.args)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertNotIn('private-string', result.stderr)
        self.assertEqual(self.memory.read_bytes(), initial)

    def test_ram_switch_requires_explicit_integrated_candidate(self):
        profile = dict(name=IDAX, build_flavor='integrated')
        target = dict(fair=True, branching_zero=True, host_source='off')
        self.assertIsNone(ram_policy(target, profile))
        for build in (SPARSE_BUILD, AHEAD_BUILD):
            control = dict(target, optimization_build=build)
            candidate = dict(control, ram_lower='buffered')
            self.assertEqual(ram_policy(control, profile), 'direct')
            self.assertEqual(ram_policy(candidate, profile), 'buffered')
            with self.assertRaises(ValueError):
                ram_policy(candidate, dict(name=UPSTREAM, build_flavor='upstream'))
            for bad in (dict(target, ram_lower='buffered'), dict(candidate, ram_lower='direct'),
                        dict(candidate, ram_lower=None), dict(candidate, branching_zero=False)):
                with self.assertRaises(ValueError):
                    ram_policy(bad, profile)


def test_config_owns_aliases_not_other_sandboxes(tmp_path):
    directory = tmp_path / 'overlaybd'
    directory.mkdir()
    layers = directory / 'runtime-layers'
    layers.mkdir()
    bodies = [layers / 'managed-base.commit', layers / 'snapshot.commit', directory / 'upper.data']
    for path in bodies:
        path.write_bytes(bytes(4096))
    alias = tmp_path / 'repository-hardlink'
    os.link(bodies[1], alias)
    image = dict(upper=dict(mode='hybridLogStructured', data='./upper.data'),
                 lowers=[dict(file=str(p)) for p in bodies[:2]])
    (directory / 'image.json').write_text(json.dumps(image))
    sources = payloads(SimpleNamespace(output=tmp_path), tmp_path, False)
    profile = get_profile(UPSTREAM, fair=True)
    other = tmp_path / 'upper.data'
    other.write_text('unrelated')
    with ExitStack() as stack:
        stack.enter_context(other.open('rb'))
        for path in (bodies[0], alias, bodies[2]):
            stack.callback(os.close, os.open(path, os.O_RDONLY | os.O_DIRECT))
        record = dict(storage_pid=os.getpid(), root_sources=sources, body_io_fds=descriptors(os.getpid(), sources))
        assert len(record['body_io_fds']) == 3
        assert check_root_io(record, profile)['body_direct_io']
        with pytest.raises(ValueError, match='missing'):
            check_root_io(dict(record, body_io_fds=record['body_io_fds'][1:]), profile)
        stack.enter_context(bodies[1].open('rb'))
        with pytest.raises(ValueError, match='buffered'):
            check_root_io(dict(record, body_io_fds=descriptors(os.getpid(), sources)), profile)
