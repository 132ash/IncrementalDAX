import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from backend_profiles import PROFILES, get_profile, ksm_lease, write_parameter
from evaluation.rollout.backends import (IO_DIAGNOSTICS, MAIN_BACKENDS, OVERLAYBD_BUFFERED,
                                         OVERLAYBD_RESIDENT, require_upstream)
from evaluation.rollout.runtime import body_io, checked_body_io, image_layers, resident_mappings, validate_profile


class ProfileTests(unittest.TestCase):
    def test_resident_diagnostic_is_opt_in_and_requires_read_only_shared_mappings(self):
        diagnostic = get_profile(OVERLAYBD_RESIDENT)
        normal = get_profile('overlaybd-preserve')
        self.assertEqual(diagnostic, dict(normal, name=OVERLAYBD_RESIDENT, env={'IDAX_RESIDENT_READS': '1'}))
        validate_profile(diagnostic)
        with self.assertRaises(ValueError):
            require_upstream(OVERLAYBD_RESIDENT)
        for original in (normal, diagnostic):
            for changes in (dict(body_direct_io=False), dict(durable_flush=False),
                            dict(env={} if original == diagnostic else diagnostic['env'])):
                with self.assertRaises(ValueError):
                    validate_profile(dict(original, **changes))
        row = '1000-2000 r--s 00000000 08:01 42 /home/image-cache/c/overlaybd.commit'
        layers = {(8, 1, 42)}
        for invalid in ('', row.replace('r--s','r--p'), row.replace('r--s','rw-s'),
                        row.replace('42','43'), row.replace('08:01','08:02'),
                        row.replace('image-cache','other'), row + ' (deleted)'):
            with self.assertRaisesRegex(ValueError, 'mapping'):
                resident_mappings(invalid, layers)
            self.assertEqual(resident_mappings(invalid+'\n'+row, layers), 1)

    def test_resident_layers_use_alias_and_require_sealed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'nested/runtime'
            alias = Path(tmp)/'short'
            work = output/'service/firecracker-work/vm'
            directory = work/'overlaybd'
            directory.mkdir(parents=True)
            alias.symlink_to(output)
            commit = output/'service/image-cache/commits/c/overlaybd.commit'
            commit.parent.mkdir(parents=True)
            commit.touch()
            session = Mock(short_path=alias, output=output)
            name = os.path.relpath(commit, alias/directory.relative_to(output))
            (directory/'image.json').write_text(json.dumps({'lowers': [{'file': name}]}))
            with self.assertRaisesRegex(ValueError, 'writable'):
                image_layers(session, work)
            commit.chmod(0o444)
            info = commit.stat()
            expected = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
            self.assertEqual(image_layers(session, work), {expected})

    def test_restored_root_uses_managed_layer_and_ignores_ram_in_same_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'runtime'
            work = output/'service/firecracker-work/child'
            directory = work/'overlaybd'
            directory.mkdir(parents=True)
            alias = Path(tmp)/'short'
            alias.symlink_to(output)
            managed = alias/'service/snapshot-store/repository/managed-layers'
            managed.mkdir(parents=True)
            root, ram = (managed/('sha256_' + c*64 + '.overlaybd.commit') for c in 'ab')
            for layer in (root, ram):
                layer.touch(mode=0o444)
            (directory/'image.json').write_text(json.dumps({'lowers': [{'file': str(root)}]}))
            session = Mock(short_path=alias, output=output)
            layers = image_layers(session, work)
            self.assertEqual(len(layers), 1)
            def mapping(path):
                st = path.stat()
                dev = f'{os.major(st.st_dev):x}:{os.minor(st.st_dev):x}'
                return f'1000-2000 r--s 00000000 {dev} {st.st_ino} {path.resolve()}'
            with self.assertRaisesRegex(ValueError, 'mapping'):
                resident_mappings(mapping(ram), layers)
            self.assertEqual(resident_mappings(mapping(root)+'\n'+mapping(ram), layers), 1)
            with ram.open('rb'):
                with self.assertRaisesRegex(ValueError, 'descriptors'):
                    body_io(os.getpid(), work, layers)
                with root.open('rb'):
                    rows = body_io(os.getpid(), work, layers)
                    self.assertEqual([r['file'] for r in rows], ['overlaybd.commit'])
                    self.assertFalse(checked_body_io(rows, False))

    def test_buffered_diagnostic_only_changes_overlaybd_body_policy(self):
        from IDAX_sandbox.scripts import configure
        from evaluation_runtime import service_config
        self.assertEqual(MAIN_BACKENDS, ('agentenv-upstream', 'overlaybd-preserve', 'idax-full'))
        with self.assertRaises(ValueError):
            require_upstream(OVERLAYBD_BUFFERED)
        normal, diagnostic = get_profile('overlaybd-preserve'), get_profile(OVERLAYBD_BUFFERED)
        self.assertEqual(diagnostic, dict(normal, name=OVERLAYBD_BUFFERED, body_direct_io=False))
        self.assertTrue(normal['body_direct_io'] and diagnostic['durable_flush'])
        validate_profile(diagnostic)
        for changes in (dict(body_direct_io=True), dict(durable_flush=False), dict(env={'IDAX_EXTRA': '1'})):
            with self.assertRaises(ValueError):
                validate_profile(dict(diagnostic, **changes))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'config').mkdir()
            (root/'config/tools-version').write_text('test')
            files = ('firecracker', 'kernel', 'tools', 'uvm-ublk-daemon')
            manifest = dict(tools_version='test', envd_version='test', artifacts={k: dict(path=k) for k in files})
            for path in (None, root/'build-manifest.json'):
                target = dict(idax_root=tmp, manifest_path=path)
                with patch.object(configure, 'load_manifest', return_value=manifest):
                    base, buffered = [service_config(target, p, dict(guest_kernel_path='kernel'), root/'run')
                                      for p in (normal, diagnostic)]
                self.assertIs(base['ublk']['overlaybd']['body_direct_io'], True)
                base['ublk']['overlaybd']['body_direct_io'] = False
                self.assertEqual(buffered, base)

    def test_buffered_diagnostic_requires_nonempty_uniform_fd_evidence(self):
        self.assertIs(checked_body_io([dict(direct=False)] * 2, False), False)
        for flags in ([], [True], [False, True], [False, 'unknown'], [None]):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, 'buffered'):
                checked_body_io([dict(direct=v) for v in flags], False)
        self.assertEqual(checked_body_io([], 'unknown'), 'unknown')
        self.assertIs(checked_body_io([dict(direct=True)], True), True)
        with self.assertRaisesRegex(ValueError, 'direct'):
            checked_body_io([], True)

    def test_async_policy_readback_converges_or_fails(self):
        path=Mock();path.read_text.side_effect=['old','new']
        with patch('backend_profiles.time.sleep'):
            write_parameter(path,'new')
        path.write_text.assert_called_once_with('new\n')
        path=Mock();path.read_text.return_value='old'
        with patch('backend_profiles.time.monotonic',side_effect=[0,2]):
            with self.assertRaisesRegex(RuntimeError,'readback differs'):write_parameter(path,'new')

    def test_profiles_and_exception_restore(self):
        self.assertEqual(set(PROFILES), {*MAIN_BACKENDS, *IO_DIAGNOSTICS, 'idax-static-base',
                                         'overlaybd-damon', 'overlaybd-ksm'})
        self.assertEqual(get_profile("agentenv-upstream")["build_flavor"], "upstream")
        self.assertEqual(get_profile('idax-static-base')['env']['IDAX_INCREMENTAL_SEAL'], 'off')
        self.assertEqual(get_profile('idax-full')['env']['IDAX_INCREMENTAL_SEAL'], 'on')
        self.assertTrue(get_profile('overlaybd-damon')['damon'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = dict(run='0', pages_to_scan='87', sleep_millisecs='31')
            for key, value in old.items():(root/key).write_text(value)
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                with ksm_lease(get_profile('overlaybd-ksm', ksm='aggressive'), root):
                    self.assertEqual((root/'run').read_text().strip(), '1')
                    raise RuntimeError('injected')
            self.assertEqual({k:(root/k).read_text() for k in old}, old)
