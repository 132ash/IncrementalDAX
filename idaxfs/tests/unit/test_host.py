#!/usr/bin/env python3
"""Check persistence ordering and final-status fencing without starting VMs."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'linux/qemu'))
import checkpoint
from overlaybd import OverlayCheckpoint


class HostTests(unittest.TestCase):
    def test_all_payloads_sync_before_renames_and_one_directory_sync(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            entries = [(root / 'bindings.json', [1]), (root / 'install.json', {'generation': 2})]
            events = []
            fsync, replace = os.fsync, Path.replace

            def sync(fd):
                events.append('directory' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file')
                return fsync(fd)

            def rename(source, target):
                events.append('rename')
                return replace(source, target)

            with patch.object(checkpoint.os, 'fsync', sync), patch.object(Path, 'replace', rename):
                checkpoint.durable_many(entries)
            self.assertEqual(events, ['file', 'file', 'rename', 'rename', 'directory'])
            self.assertEqual([json.loads(p.read_text()) for p, _ in entries], [v for _, v in entries])

    def test_failed_phase_keeps_marker_old_and_replay_repairs_partial_renames(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            peers = [root / 'bindings.json', root / 'install.json']
            for path in peers:
                checkpoint.durable(path, {'generation': 1})
            checkpoint.durable(root / 'published.json', {'generation': 1})
            entries = [(path, {'generation': 2}) for path in peers]
            replace = Path.replace

            def fail_second(source, target):
                if target == peers[1]:
                    raise OSError('injected rename failure')
                return replace(source, target)

            with patch.object(Path, 'replace', fail_second):
                with self.assertRaises(OSError):
                    checkpoint.durable_many(entries)
            self.assertEqual(json.loads((root / 'published.json').read_text())['generation'], 1)
            checkpoint.durable_many(entries)
            checkpoint.durable(root / 'published.json', {'generation': 2})
            self.assertTrue(all(json.loads(p.read_text())['generation'] == 2 for p in peers))

    def test_failed_payload_sync_does_not_rename_any_peer(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            peers = [root / 'bindings.json', root / 'install.json']
            for path in peers:
                checkpoint.durable(path, 1)
            sync = os.fsync
            calls = 0

            def fail_second(fd):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError('injected sync failure')
                return sync(fd)

            with patch.object(checkpoint.os, 'fsync', fail_second):
                with self.assertRaises(OSError):
                    checkpoint.durable_many([(path, 2) for path in peers])
            self.assertEqual([json.loads(p.read_text()) for p in peers], [1, 1])
            checkpoint.durable_many([(path, 2) for path in peers])
            self.assertEqual([json.loads(p.read_text()) for p in peers], [2, 2])

    def test_reused_final_status_is_checked_and_stale_sequence_cannot_seal(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            upper = root / 'upper'
            upper.write_bytes(bytes(8192))
            metadata = upper.stat()
            identity = dict(device=metadata.st_dev, inode=metadata.st_ino, epoch=1, owner='test')
            status = dict(path=str(upper), length=8192, identity=identity, sequence=1,
                          pages=[dict(logical=0, offset=4096, identity=identity)])
            calls = []

            def call(operation, **kwargs):
                calls.append(operation)
                if operation == 'prepare':
                    return dict(identity=dict(identity, epoch=2), path='next')
                if operation == 'seal':
                    raise RuntimeError('stale final sequence')
                raise AssertionError('unexpected status refetch')

            service = types.SimpleNamespace(length=8192, storage_workers={}, call=call)
            qmp = types.SimpleNamespace(execute=lambda *args, **kwargs: [])
            ctl = OverlayCheckpoint(root / 'checkpoint', qmp, root / 'catalog', 'unused', os.getpid(), service)
            txn = ctl.begin(2, 'base', upper, [{'logical': 0}], status=status)
            self.assertEqual(calls, ['prepare'])
            with self.assertRaisesRegex(RuntimeError, 'stale final sequence'):
                ctl.commit(txn)
            self.assertFalse((root / 'checkpoint/published.json').exists())
            with self.assertRaisesRegex(ValueError, 'stale view length'):
                ctl.begin(3, 'base', upper, [{'logical': 0}], status=dict(status, length=4096))
            with self.assertRaisesRegex(ValueError, 'stale upper identity'):
                ctl.begin(3, 'base', upper, [{'logical': 0}],
                          status=dict(status, identity=dict(identity, inode=metadata.st_ino + 1)))


if __name__ == '__main__':
    unittest.main()
