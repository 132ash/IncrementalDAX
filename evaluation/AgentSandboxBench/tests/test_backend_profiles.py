import json
import os
import sys
import tempfile
import unittest
from itertools import product
from unittest.mock import Mock, patch
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from backend_profiles import get_profile, ksm_lease, legacy_profile, write_parameter
from evaluation.rollout.backends import IDAX, MAIN_BACKENDS, UPSTREAM, a_options, require_upstream
from evaluation.rollout.runtime import service_environment, validate_profile
from evaluation.rollout.vm.evidence import body_io, checked_body_io, image_layers, native_layers
from prepared_image_cache import cache_key


class ProfileTests(unittest.TestCase):
    def test_only_a_changes_with_upstream_settings(self):
        self.assertEqual(MAIN_BACKENDS, (UPSTREAM, IDAX))
        self.assertEqual(a_options({}), dict(a_direct_io=False, a_damon=True))
        native = get_profile(IDAX)
        self.assertTrue(native['body_direct_io'] and native['durable_flush'])
        self.assertEqual(native['env']['IDAX_INCREMENTAL_SEAL'], 'on')
        with self.assertRaises(ValueError):
            require_upstream(IDAX)
        for direct, damon in product((False, True), repeat=2):
            settings = dict(a_direct_io=direct, a_damon=damon)
            profile = get_profile(UPSTREAM, **settings)
            self.assertEqual(profile['build_flavor'], 'upstream')
            self.assertIs(profile['damon'], damon)
            self.assertIs(profile['lower_direct_io'], direct)
            self.assertFalse(profile['upper_direct_io'] or profile['body_direct_io'])
            self.assertEqual(profile['env'], {})
            self.assertEqual(get_profile(IDAX, **settings), native)
            validate_profile(profile, settings)
            validate_profile(native, settings)
            with patch.dict(os.environ, IDAX_TEST='inherited'):
                env = service_environment(profile, 9000, 'test', '/tmp', '/tmp')
            self.assertFalse(any(key.startswith('IDAX_') for key in env))
            for changes in (dict(body_direct_io=True), dict(durable_flush=True),
                            dict(lower_direct_io=not direct), dict(upper_direct_io=True),
                            dict(damon=not damon), dict(env={'IDAX_EXTRA': '1'})):
                with self.assertRaises(ValueError):
                    validate_profile(dict(profile, **changes), settings)
        for key in ('a_direct_io', 'a_damon'):
            for value in ('off', 1, None):
                with self.assertRaises(ValueError):
                    a_options({key: value})

    def test_prepared_image_cache_keys_follow_effective_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp)/'server'
            binary.touch()
            image = {'reference': 'local/task@sha256:' + 'a' * 64}
            tasks = [dict(spec=dict(task_id='test', image=image))]
            keys = {name: set() for name in MAIN_BACKENDS}
            for name in MAIN_BACKENDS:
                target = dict(idax_root=tmp, backend=name, artifacts={'server': binary})
                for direct, damon in product((False, True), repeat=2):
                    profile = get_profile(name, a_direct_io=direct, a_damon=damon)
                    key, spec = cache_key(target, profile, {}, tasks)
                    self.assertEqual(spec['lower_direct_io'], profile['lower_direct_io'])
                    self.assertEqual(spec['damon'], profile['damon'])
                    keys[name].add(key)
            self.assertEqual(len(keys[UPSTREAM]), 4)
            self.assertEqual(len(keys[IDAX]), 1)
            self.assertTrue(keys[UPSTREAM].isdisjoint(keys[IDAX]))

    def test_root_layers_use_alias_and_require_sealed_files(self):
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
            upper = directory/'upper.data'
            upper.touch()
            with ram.open('rb'), upper.open('rb'):
                with self.assertRaisesRegex(ValueError, 'descriptors'):
                    body_io(os.getpid(), work, layers)
                with root.open('rb'):
                    rows = body_io(os.getpid(), work, layers)
                    self.assertCountEqual([r['file'] for r in rows], ['overlaybd.commit', 'upper.data'])
                    self.assertFalse(checked_body_io(rows, get_profile(UPSTREAM))['body_direct_io'])
                replacement = managed/'new'
                replacement.touch(mode=0o444)
                replacement.replace(root)
                with root.open('rb'), self.assertRaisesRegex(ValueError, 'descriptors'):
                    body_io(os.getpid(), work, layers)

    def test_native_restore_requires_all_indexed_sources_by_inode(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            directory = work/'native'
            directory.mkdir()
            sources = [directory/'source-1', directory/'source-2']
            alias = directory/'different-name'
            upper = directory/'upper.data'
            unrelated = directory/'base.data'
            for path in (*sources, upper, unrelated):
                path.touch()
            os.link(sources[0], alias)
            (directory/'image.json').write_text(json.dumps(dict(nativeIndex='root.json')))
            root = dict(sources=[None] + [dict(path=str(p)) for p in sources],
                        nodes=[dict(path=str(unrelated))])
            (directory/'root.json').write_text(json.dumps(root))
            layers = native_layers(work)
            with unrelated.open(), alias.open(), upper.open():
                with self.assertRaisesRegex(ValueError, 'descriptors'):
                    body_io(os.getpid(), work, layers, native=True)
                with sources[1].open():
                    rows = body_io(os.getpid(), work, layers, native=True)
                    self.assertCountEqual([r['file'] for r in rows], [alias.name, sources[1].name, upper.name])
                    self.assertTrue(checked_body_io([dict(r, direct=True) for r in rows],
                                                    get_profile(IDAX))['body_direct_io'])

    def test_root_io_needs_uniform_evidence_for_each_layer(self):
        for name, direct in ((UPSTREAM, False), (UPSTREAM, True), (IDAX, True)):
            profile = get_profile(name, a_direct_io=direct)
            lower = 'base.data' if name == IDAX else 'overlaybd.commit'
            rows = [dict(file=lower, role='lower', direct=direct),
                    dict(file='upper.data', role='upper', direct=name == IDAX)]
            expected = {k: profile[k] for k in ('lower_direct_io', 'upper_direct_io', 'body_direct_io')}
            self.assertEqual(checked_body_io(rows, profile), expected)
            for row in rows:
                with self.assertRaisesRegex(ValueError, 'missing'):
                    checked_body_io([row], profile)
                for bad in (not row['direct'], 'unknown', None, int(row['direct'])):
                    with self.assertRaisesRegex(ValueError, row['role']):
                        checked_body_io([*rows, dict(row, direct=bad)], profile)

    def test_async_policy_readback_converges_or_fails(self):
        path=Mock();path.read_text.side_effect=['old','new']
        with patch('backend_profiles.time.sleep'):
            write_parameter(path,'new')
        path.write_text.assert_called_once_with('new\n')
        path=Mock();path.read_text.return_value='old'
        with patch('backend_profiles.time.monotonic',side_effect=[0,2]):
            with self.assertRaisesRegex(RuntimeError,'readback differs'):write_parameter(path,'new')

    def test_legacy_ksm_exception_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = dict(run='0', pages_to_scan='87', sleep_millisecs='31')
            for key, value in old.items():(root/key).write_text(value)
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                with ksm_lease(legacy_profile('overlaybd-ksm', 'aggressive'), root):
                    self.assertEqual((root/'run').read_text().strip(), '1')
                    raise RuntimeError('injected')
            self.assertEqual({k:(root/k).read_text() for k in old}, old)
