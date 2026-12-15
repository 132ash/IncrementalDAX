"""Real mincore on disposable pages only. No VM or global cache changes."""
import json
import mmap
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from evaluation_runtime import write_json
from evaluation.rollout.backends import DROP, IDAX, STATIC, UPSTREAM, ZERO_POLICY, get_profile
from prepared_image_cache import cache_key, identity
from zero_residency import PAGE, audit_zero_residency, cache_digest, check_zero_residency


class ZeroResidency(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = self.root = Path(directory.name)
        self.cache = root/'service/image-cache'
        self.layer = self.cache/'commits/one/overlaybd.commit'
        self.kernel = root/'vmlinux'
        self.tools = root/'tools.ext4'
        self.data = root/'task.ext4'
        for path in (self.layer, self.kernel, self.tools, self.data):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'x'*PAGE)
        self.alias = self.cache/'commits/two/overlaybd.commit'
        self.alias.parent.mkdir(parents=True)
        os.link(self.layer, self.alias)
        config = self.cache/'configs/fixture-image.json'
        config.parent.mkdir()
        write_json(config, dict(lowers=[dict(file=str(p)) for p in (self.layer, self.alias)]))
        tools = root/'deps/tools/v/tools.ext4'
        tools.parent.mkdir(parents=True)
        tools.symlink_to(self.tools)
        self.session = SimpleNamespace(output=root, config=dict(
            kernel=dict(image_path=str(self.kernel)), tools=dict(version='v'), deps_path=str(root/'deps'),
            image=dict(cache=dict(root_dir=str(self.cache)))))
        spec = dict(storage_mode='overlaybd', build_id='build', images=['image'],
                    binaries={str(p): identity(p) for p in (self.kernel, self.tools)})
        key = cache_digest(spec)
        self.installed = dict(
            require_prepared=True, native_bases=[], spec=spec, cache_key=key, root=str(root/(key[:16]+'-prep')),
            files=[dict(path=str(p), shared=True, **identity(p)) for p in (self.layer, self.alias)],
            external=[dict(path=str(p), kind=kind, **identity(p)) for kind, p in
                      [('kernel', self.kernel), ('tools', self.tools), ('task_data', self.data)]])
        write_json(root/'prepared-cache.json', self.installed)
        self.receipt = root/'pre-run-backing-residency.json'

    def measure(self):
        return check_zero_residency(self.installed, self.session, 'run', self.root, write_json)

    def test_pass_and_portable_audit_with_distinct_inodes(self):
        with patch('os.sync', side_effect=AssertionError('global sync')):
            report = self.measure()
        self.assertEqual(report['resident_bytes'], 0)
        self.assertEqual(len(report['files']), 4)
        self.assertEqual(report['by_kind']['overlaybd']['files'], 1)
        self.assertGreater(report['before_resident_bytes'], 0)
        result = dict(run_id='run', host_cache_policy=ZERO_POLICY, build_id='build',
                      prepared_cache_key=self.installed['cache_key'], prepared_cache_root=self.installed['root'],
                      pre_run_backing_resident_bytes=0, pre_run_backing_by_kind=report['by_kind'],
                      rollout_start_monotonic_ns=time.monotonic_ns())
        self.assertEqual(report, audit_zero_residency(self.root, result))
        with self.assertRaises(ValueError):
            audit_zero_residency(self.root, dict(result, run_id='other'))
        with self.assertRaises(ValueError):
            audit_zero_residency(self.root, dict(result, rollout_start_monotonic_ns=report['checked_ns']-1))
        report['files'][0]['resident_bytes'] = PAGE
        write_json(self.receipt, report)
        with self.assertRaises(ValueError):
            audit_zero_residency(self.root, result)
        report['files'].pop(0)
        write_json(self.receipt, report)
        with self.assertRaises(ValueError):
            audit_zero_residency(self.root, result)

    def test_one_mapped_page_rejected(self):
        with self.tools.open('rb') as stream, mmap.mmap(stream.fileno(), PAGE, access=mmap.ACCESS_READ) as pinned:
            self.assertEqual(pinned[0], ord('x'))
            with self.assertRaisesRegex(ValueError, 'residency after eviction'):
                self.measure()
            report = json.loads(self.receipt.read_text())
            self.assertEqual(report['status'], 'FAIL')
            self.assertEqual(report['by_kind']['tools']['resident_bytes'], PAGE)

    def test_service_refault_earlier_file_before_final_pass(self):
        advise = os.posix_fadvise
        def refault(fd, *args):
            advise(fd, *args)
            if os.fstat(fd).st_ino == self.data.stat().st_ino:
                self.layer.read_bytes()
        with patch('os.posix_fadvise', refault), self.assertRaisesRegex(ValueError, 'residency after eviction'):
            self.measure()
        report = json.loads(self.receipt.read_text())
        self.assertEqual(report['by_kind']['overlaybd']['resident_bytes'], PAGE)

    def test_missing_or_substituted_file(self):
        self.installed['files'].pop()
        with self.assertRaisesRegex(ValueError, 'extra OverlayBD'):
            self.measure()
        self.assertEqual(json.loads(self.receipt.read_text())['status'], 'FAIL')
        self.installed['files'].append(dict(path=str(self.alias), shared=True, **identity(self.alias)))
        self.session.config['kernel']['image_path'] = str(self.tools)
        with self.assertRaisesRegex(ValueError, 'wrong external image'):
            self.measure()
        self.session.config['kernel']['image_path'] = str(self.kernel)
        self.installed['external'].pop(0)
        with self.assertRaisesRegex(ValueError, 'missing external'):
            self.measure()

    def test_permission_failure_prevents_pass(self):
        with patch('zero_residency.mincore_permission', side_effect=PermissionError), self.assertRaises(PermissionError):
            self.measure()
        self.assertEqual(json.loads(self.receipt.read_text())['status'], 'FAIL')

    def test_drop_reuses_upstream_but_static_distinct(self):
        def key(backend):
            target = dict(backend=backend, idax_root=self.root, artifacts=dict(kernel=self.kernel))
            return cache_key(target, get_profile(backend), {}, [])
        self.assertEqual(key(UPSTREAM), key(DROP))
        self.assertNotEqual(key(IDAX)[0], key(STATIC)[0])
