import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from backend_profiles import PROFILES, get_profile, ksm_lease, write_parameter


class ProfileTests(unittest.TestCase):
    def test_async_policy_readback_converges_or_fails(self):
        path=Mock();path.read_text.side_effect=['old','new']
        with patch('backend_profiles.time.sleep'):
            write_parameter(path,'new')
        path.write_text.assert_called_once_with('new\n')
        path=Mock();path.read_text.return_value='old'
        with patch('backend_profiles.time.monotonic',side_effect=[0,2]):
            with self.assertRaisesRegex(RuntimeError,'readback differs'):write_parameter(path,'new')

    def test_profiles_and_exception_restore(self):
        self.assertEqual(len(PROFILES), 6)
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
