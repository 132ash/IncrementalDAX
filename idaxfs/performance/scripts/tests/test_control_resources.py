"""Snapshot detachment supports both generations of selected guest code."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'benchmarks/support'))
from control_channel import guest_command_resources


class ResourceTests(unittest.TestCase):
    def detach(self, support, helper):
        with patch.object(sys, '_idax_support_root', str(support), create=True), \
             patch.dict(sys.modules, catalog_query=helper), \
             patch.object(Path, 'read_text', return_value='1 0 0:0 / /host-selected rw - 9p host rw\n'), \
             patch.object(Path, 'exists', return_value=True), \
             patch('os.chdir'), patch('subprocess.run') as run:
            self.assertFalse(guest_command_resources('COMMAND', {'operation': 'unmount-host'}))
            run.assert_called_once_with(['umount', '/host-selected'], check=True)

    def test_legacy_snapshot_detaches_without_optional_query_module(self):
        with tempfile.TemporaryDirectory() as name:
            helper = SimpleNamespace(NATIVE=None, initialize_native=Mock())
            self.detach(Path(name), helper)
            helper.initialize_native.assert_not_called()

    def test_query_helper_initializes_before_its_source_mount_detaches(self):
        with tempfile.TemporaryDirectory() as name:
            support = Path(name)
            (support / 'catalog_query.py').touch()
            helper = SimpleNamespace(NATIVE=None, initialize_native=Mock())
            self.detach(support, helper)
            helper.initialize_native.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
