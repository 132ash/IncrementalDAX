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
from test_runtime import FakeQMP


class HostTests(unittest.TestCase):
    def test_prepared_handoff_registers_only_new_members_and_hides_candidates(self):
        from bindings import BindingManager
        class PreparedQMP(FakeQMP):
            def execute(self, name, args=None, fd=None):
                if name in ('x-idax-prepare-ranges', 'x-idax-prepare-more'):
                    out = super().execute('x-idax-bind-ranges', args, fd)
                    for b in out:
                        b.update(ready=False, prepared=True)
                    return out
                return super().execute(name, args, fd)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'leases').mkdir()
            path = root / 'upper'
            path.write_bytes(b'A' * (6 * 4096))
            st = path.stat()
            manifest = dict(version=2, delta=True, generation=2, length=8*4096, catalog=str(root),
                sources=[dict(layer=1, path=str(path), device=st.st_dev, inode=st.st_ino)],
                extents=[[0, 4096, 0, 4096], [3*4096, 4096, 0, 4*4096]])
            identity = dict(owner='test', epoch=1, device=st.st_dev, inode=st.st_ino)
            def changes(operation, **kw):
                self.assertEqual(operation, 'layout_changes')
                return dict(reset=False, layout_revision=3, chunks=[dict(logical=0, members=11,
                    runs=[dict(first=0, pages=2, offset=4096), dict(first=3, pages=1, offset=16384)])])
            worker = types.SimpleNamespace(call=lambda *a, **kw: dict(manifest=manifest))
            service = types.SimpleNamespace(storage_workers={('unused',str(root)): worker}, call=changes)
            qmp = PreparedQMP()
            ctl = OverlayCheckpoint(root/'checkpoint', qmp, root, 'unused', os.getpid(), service)
            def status(revision, pages):
                return dict(layout_revision=revision, receipt_pages=pages, length=8*4096, identity=identity,
                    layout_cursor=dict(identity=identity, revision=revision, session='test'),
                    prepared=dict(record='candidate', path=str(path), pages=pages, layer=1, prepared_nodes=51))
            first = ctl.prepare_handoff(status(2,2), 2)
            self.assertEqual(sum(e[2] for e in first['ranges']), 2*4096)
            self.assertTrue(all(not b['ready'] for b in qmp.records.values()))
            with self.assertRaisesRegex(ValueError, 'candidate needs activation'):
                BindingManager(qmp).publish(manifest)
            calls = len(qmp.calls)
            same = ctl.prepare_handoff(status(2,2), 2, first)
            self.assertEqual(same['ranges'], [])
            self.assertEqual(len(qmp.calls), calls)
            manifest['extents'].insert(1, [4096, 4096, 0, 2*4096])
            calls = len(qmp.calls)
            coherent = changes('layout_changes')
            # The live writer may have moved beyond this coherent candidate.
            # Its cached delta must avoid querying a newer service revision.
            with patch.object(service, 'call', side_effect=AssertionError('refetched live layout')):
                tail = ctl.prepare_handoff(status(3,3), 2, first, changes=coherent)
            self.assertNotIn('getfd', qmp.calls[calls:])
            self.assertNotIn('x-query-idax', qmp.calls[calls:])
            self.assertEqual([(e[0],e[2],e[5]) for e in tail['ranges']], [(4096,4096,8192)])
            self.assertEqual(first['members'], {0: 9}, 'acknowledged snapshot must remain immutable')
            self.assertEqual(tail['members'], {0: 11})
            empty = ctl.prepare_handoff(status(0,0), 2)
            late = ctl.prepare_handoff(status(3,3), 2, empty)
            self.assertEqual(sum(e[2] for e in late['ranges']), 3*4096)

    def test_staged_commit_replays_descriptor_without_expanding_extents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upper = root / 'upper'
            upper.write_bytes(b'A' * 8192)
            st = upper.stat()
            identity = dict(owner='test', epoch=1, device=st.st_dev, inode=st.st_ino)
            def call(operation, **kwargs):
                if operation == 'prepare':
                    return dict(identity=dict(identity, epoch=2), path='next')
                self.assertEqual(operation, 'seal')
                return dict(fence=dict(identity=identity, sequence=2), layout_revision=1)
            service = types.SimpleNamespace(storage_workers={}, call=call)
            qmp = FakeQMP()
            execute = qmp.execute
            def activate(name, args=None, fd=None):
                if name == 'x-idax-activate':
                    self.assertEqual(args['inode'], st.st_ino)
                    return []
                return execute(name, args, fd)
            qmp.execute = activate
            def controller():
                return OverlayCheckpoint(root/'checkpoint', qmp, root, 'unused', os.getpid(), service)
            ctl = controller()
            status = dict(receipt_pages=1, layout_revision=1, identity=identity, sequence=2,
                length=8192, path=str(upper), prepared=dict(record='candidate'))
            handoff = dict(pages=1, revision=1, layer=3)
            txn = ctl.begin_staged(2, 'base', status, 1, handoff)
            upper.chmod(0o444)
            descriptor = dict(version=3, generation=2, length=8192, sealed_layer=3,
                index_append_bytes=0, body_copy_bytes=0,
                sources=[dict(layer=3, path=str(upper), device=st.st_dev, inode=st.st_ino)])
            checkpoint.durable(txn.parent/'delta-2.json', descriptor)
            with self.assertRaisesRegex(RuntimeError, 'injected after-publish'):
                ctl.commit(txn, fault='after-publish')
            self.assertTrue((txn.parent/'published.json').exists())
            delta = controller().commit(txn)
            self.assertEqual(delta['extents'], [])
            self.assertEqual(delta['pages'], 1)
            self.assertTrue(delta['staged'])

    def test_compact_commit_restarts_after_seal_bind_and_publication(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / 'leases').mkdir()
            upper = root / 'upper'
            upper.write_bytes(b'A' * 8192)
            metadata = upper.stat()
            identity = dict(device=metadata.st_dev, inode=metadata.st_ino, epoch=1, owner='test')
            receipts = [dict(logical=n, offset=n, identity=identity) for n in (0, 4096)]
            status = dict(path=str(upper), length=8192, identity=identity, sequence=2, pages=receipts)

            def call(operation, **kwargs):
                if operation == 'prepare':
                    return dict(identity=dict(identity, epoch=2), path='next')
                if operation == 'seal':
                    return dict(fence=dict(identity=identity, sequence=2),
                                pages=[[0, 0, 1, 1], [4096, 4096, 1, 2]])
                raise AssertionError(operation)

            service = types.SimpleNamespace(length=8192, storage_workers={}, call=call)
            qmp = FakeQMP()
            def controller(**kwargs):
                return OverlayCheckpoint(root / 'checkpoint', qmp, root, 'unused',
                                         os.getpid(), service, **kwargs)

            ctl = controller(compact_handoff=True)
            txn = ctl.begin(2, 'base', upper, [0, 4096], status=status)
            upper.chmod(0o444)
            with self.assertRaisesRegex(RuntimeError, 'injected after-seal'):
                ctl.commit(txn, fault='after-seal')
            self.assertFalse((txn.parent / 'published.json').exists())
            manifest = dict(version=2, delta=True, generation=2, length=8192, catalog=str(root),
                sealed_layer=1, index_append_bytes=64, body_copy_bytes=0,
                sources=[dict(layer=1, path=str(upper), device=metadata.st_dev, inode=metadata.st_ino)],
                extents=[[0, 8192, 0, 0]])
            checkpoint.durable(txn.parent / 'delta-2.json', manifest)
            # The persisted transaction selects the wire format on restart.
            ctl = controller()
            with self.assertRaisesRegex(RuntimeError, 'injected after-bind'):
                ctl.commit(txn, fault='after-bind')
            self.assertEqual(len(qmp.records), 1)
            self.assertFalse((txn.parent / 'published.json').exists())
            ctl = controller()
            with self.assertRaisesRegex(RuntimeError, 'injected after-publish'):
                ctl.commit(txn, fault='after-publish')
            payload = (txn.parent / 'handoff-2.bin').read_bytes()
            self.assertEqual(payload, ctl.handoff)
            self.assertEqual(len(payload), 48 + 2 * 16 + 40)
            ctl = controller()
            delta = ctl.commit(txn)
            self.assertEqual(delta['extents'], [(0, 0, 8192, 0, 1)])
            self.assertEqual(ctl.handoff, payload)
            self.assertEqual(qmp.calls.count('x-idax-bind-ranges'), 1)
            ctl.finish(2)
            self.assertFalse(json.loads((txn.parent / 'published.json').read_text())['guest_pending'])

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
            compact = OverlayCheckpoint(root / 'compact', qmp, root / 'catalog', 'unused',
                                        os.getpid(), service, compact_handoff=True)
            txn = compact.begin(2, 'base', upper, [0], status=status)
            state = json.loads(txn.read_text())
            self.assertEqual(state['changes']['count'], 1)
            payload = compact.receipt_payload(state)
            self.assertEqual(len(payload), 16)
            compact.begin(2, 'base', upper, [0], status=status)
            # A restarted controller loads the same durable receipt bytes.
            restarted = OverlayCheckpoint(root / 'compact', qmp, root / 'catalog', 'unused',
                                           os.getpid(), service, compact_handoff=True)
            self.assertEqual(restarted.receipt_payload(restarted.transaction(txn)), payload)
            Path(state['changes']['binary']).write_bytes(payload[:-1])
            with self.assertRaisesRegex(ValueError, 'transaction receipt mismatch'):
                compact.begin(2, 'base', upper, [0], status=status)


if __name__ == '__main__':
    unittest.main()
