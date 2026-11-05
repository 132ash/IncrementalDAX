"""Chunk registration is independent of data completion and final fences."""
import copy
from pathlib import Path
import tempfile
import types
import unittest
from unittest import mock

import test_receipt_staging as legacy

staging, PAGE = legacy.staging, 4096


class Service(legacy.Service):
    def change_epoch(self, epoch, count):
        super().change_epoch(epoch, count)
        self.revision = count
        self.chunks = {p // 64 * 64 * PAGE: p + 1 for p in range(count)}

    def write(self, logical, offset):
        old = next((p for p in self.status['pages'] if p['logical'] == logical), None)
        if old is None or old['offset'] != offset:
            self.revision += 1
            self.chunks[logical // (64 * PAGE) * 64 * PAGE] = self.revision
        super().write(logical, offset)

    def call(self, operation, **kw):
        if operation == 'prepare':
            return super().call(operation, **kw)
        cursor = dict(identity=self.status['identity'], session=self.session, revision=self.revision)
        if operation == 'status':
            return dict(super().call(operation), layout_cursor=copy.deepcopy(cursor), layout_revision=self.revision)
        assert operation == 'layout_changes'
        self.calls.append(operation)
        old = kw['cursor']
        reset = old is None or old['identity'] != cursor['identity'] or old['session'] != cursor['session']
        start = 0 if reset else old['revision']
        chunks = []
        for logical, revision in sorted(self.chunks.items(), key=lambda p: (p[1], p[0])):
            if revision <= start:
                continue
            members, runs = 0, []
            for page in sorted(self.status['pages'], key=lambda p: p['logical']):
                if logical <= page['logical'] < logical + 64 * PAGE:
                    first = (page['logical'] - logical) // PAGE
                    members |= 1 << first
                    runs.append(dict(first=first, pages=1, offset=page['offset']))
            chunks.append(dict(logical=logical, revision=revision, members=members, runs=runs))
        return dict(identity=copy.deepcopy(cursor['identity']), layout_cursor=copy.deepcopy(cursor),
                    layout_revision=self.revision, sequence=self.status['sequence'],
                    from_revision=start, reset=reset, chunks=chunks, chunk_pages=64,
                    receipt_pages=len(self.status['pages']), layout_chunks=len(self.chunks),
                    path=self.status['path'], length=self.status['length'])


class LayoutStagingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patch = mock.patch.object(staging.StagedUpper, '_run', return_value=None)
        patch.start()
        self.addCleanup(patch.stop)
        self.memory = legacy.legacy.Memory()
        patch = mock.patch.object(staging, 'LIBC', self.memory)
        patch.start()
        self.addCleanup(patch.stop)

    def stage(self, count=256):
        service = Service(self.root, count)
        stage = staging.StagedUpper(service, budget=2 * PAGE)
        self.addCleanup(stage.close)
        stage._poll()
        return service, stage

    def test_final_bootstrap_prepares_without_a_background_poll(self):
        service = Service(self.root, 2)
        calls = []
        def prepare(status):
            calls.append(status['layout_revision'])
            return dict(layout_revision=status['layout_revision'], record='candidate')
        service.prepare_layout = prepare
        stage = staging.StagedUpper(service, budget=0)
        self.addCleanup(stage.close)
        status = stage.finalize(compact=True)
        self.assertEqual(status['prepared']['layout_revision'], 2)
        self.assertNotIn('pages', status)
        self.assertEqual(calls, [2])
        stage.latest = legacy.NoScan(stage.latest)
        self.assertEqual(stage.finalize(compact=True)['prepared'], status['prepared'])
        self.assertEqual(calls, [2])

    def test_live_handoff_keeps_polling_and_catches_up_from_its_own_cursor(self):
        service, stage = self.stage(1)
        service.prepare_layout = lambda status: dict(layout_revision=status['layout_revision'])
        snapshots = []
        def prepare(status, generation, previous, *, changes):
            self.assertEqual(status['prepared']['layout_revision'], status['layout_revision'])
            snapshots.append(copy.deepcopy(changes))
            return dict(revision=status['layout_revision'], pages=status['receipt_pages'], ranges=[])
        controller = types.SimpleNamespace(prepare_handoff=prepare)
        first = stage.prepare_handoff(controller, 2)
        self.assertFalse(stage.stop.is_set())
        service.write(PAGE, 2 * PAGE)
        stage._poll()
        service.write(65 * PAGE, 3 * PAGE)
        stage._poll()
        service.write(2 * PAGE, 4 * PAGE)
        stage._poll()
        second = stage.prepare_handoff(controller, 2, first)
        self.assertEqual([(c['logical'], c['members']) for c in snapshots[-1]['chunks']],
                         [(64 * PAGE, 2), (0, 7)])
        self.assertEqual(second['pages'], 4)
        service.write(0, PAGE)
        stage.prepare_handoff(controller, 2, second)
        self.assertEqual(snapshots[-1]['chunks'], [])
        final = stage.finalize(compact=True)
        self.assertEqual(final['sequence'], 5)
        self.assertEqual(final['layout_revision'], 4)
        self.assertEqual(stage.metrics['handoff_calls'], 3)
        self.assertGreaterEqual(stage.metrics['handoff_ms'], 0)

    def test_live_handoff_propagates_background_error_and_rejects_finalized_worker(self):
        _, stage = self.stage(1)
        controller = mock.Mock()
        stage.error = OSError('injected staging failure')
        with self.assertRaisesRegex(OSError, 'injected staging failure'):
            stage.prepare_handoff(controller, 2)
        stage.error = None
        stage.finalize()
        with self.assertRaisesRegex(ValueError, 'already finalized'):
            stage.prepare_handoff(controller, 2)
        controller.prepare_handoff.assert_not_called()

    def test_live_and_final_polls_leave_directory_compaction_to_background(self):
        service, stage = self.stage(1)
        service.prepare_layout = lambda status: dict(layout_revision=status['layout_revision'])
        controller = types.SimpleNamespace(prepare_handoff=lambda *args, **kwargs: dict(ranges=[]))
        with mock.patch.object(service, 'call', wraps=service.call) as calls:
            stage.prepare_handoff(controller, 2)
            stage._poll()
            stage.finalize(compact=True)
        policies = [call.kwargs['compact_directory'] for call in calls.call_args_list
                    if call.args[0] == 'layout_changes']
        self.assertEqual(policies, [False, True, False])

    def test_overwrites_advance_fence_without_mapping_work(self):
        service, stage = self.stage()
        revision = stage.layout_cursor['revision']
        stage.latest = legacy.NoScan(stage.latest)
        stage.offset_owners = legacy.NoScan(stage.offset_owners)
        stage.layout_members = legacy.NoScan(stage.layout_members)
        with mock.patch.object(staging.os, 'open', side_effect=AssertionError('rewrite reopened upper')):
            for _ in range(100):
                service.write(0, PAGE)
                status = stage._poll()
        self.assertEqual(stage.layout_cursor['revision'], revision)
        self.assertEqual(status['sequence'], 356)
        self.assertEqual(stage.metrics['received_receipts'], 256)
        self.assertEqual(stage.metrics['received_chunks'], 0)
        self.assertEqual(service.calls.count('prepare'), 1)

    def test_new_member_reuses_chunk_and_keeps_sparse_members_exact(self):
        service, stage = self.stage(1)
        service.write(63 * PAGE, 2 * PAGE)
        service.write(65 * PAGE, 3 * PAGE)
        stage._poll()
        self.assertEqual(stage.layout_members, {0: 1 | (1 << 63), 64 * PAGE: 2})
        self.assertEqual(stage.metrics['received_receipts'], 3)
        self.assertEqual(stage.metrics['received_chunks'], 2)
        result = stage.finalize()
        self.assertEqual(result['sequence'], service.status['sequence'])
        self.assertEqual([p['logical'] for p in result['pages']], [0, 63 * PAGE, 65 * PAGE])

    def test_restart_and_epoch_change_rebuild_members(self):
        service, stage = self.stage()
        service.session = 'restarted'
        stage._poll()
        self.assertEqual(stage.metrics['cursor_resets'], 1)
        service.change_epoch(2, 0)
        self.assertEqual(stage.finalize()['pages'], [])
        self.assertFalse(stage.layout_members)
        self.assertFalse(self.memory.maps)

    def test_invalid_members_stream_slots_and_counts_fail(self):
        cases = {
            'membership': lambda s: s['chunks'][0].update(members=1),
            'payload': lambda s: s['chunks'][0]['runs'][0].update(offset=PAGE + 1),
            'slot changed': lambda s: s['chunks'][0]['runs'][0].update(offset=4 * PAGE),
            'incomplete incremental': lambda s: s.update(receipt_pages=999),
            'skipped cursor': lambda s: s.update(from_revision=0),
            'incomplete layout': lambda s: s.update(chunks=[]),
        }
        for message, mutate in cases.items():
            with self.subTest(message=message):
                service, stage = self.stage(1)
                service.write(PAGE, 2 * PAGE)
                original = service.call
                def bad_response(*args, **kw):
                    result = original(*args, **kw)
                    if args[0] == 'layout_changes':
                        mutate(result)
                    return result
                with mock.patch.object(service, 'call', side_effect=bad_response):
                    with self.assertRaisesRegex(ValueError, message):
                        stage._poll()
                stage.close()


if __name__ == '__main__':
    unittest.main()
