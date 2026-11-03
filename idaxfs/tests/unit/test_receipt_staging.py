#!/usr/bin/env python3
"""Incremental receipt polling, bounded selection and complete final validation."""
import copy
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'linux/qemu'))
import staging
spec = importlib.util.spec_from_file_location('staging07', ROOT / 'tests/unit/test_staging.py')
legacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)
PAGE = 4096


class Service:
    def __init__(self, root, count=1024):
        self.root = root
        self.session = 'one'
        self.calls = []
        self.received = []
        self.change_epoch(1, count)

    def change_epoch(self, epoch, count):
        path = self.root / f'upper-{epoch}'
        with path.open('wb') as f:
            f.truncate(65536 * PAGE)
        stat = path.stat()
        identity = dict(owner='test', device=stat.st_dev, inode=stat.st_ino, epoch=epoch)
        self.status = dict(identity=identity, path=str(path), length=65535 * PAGE,
                           sequence=count, pages=[dict(identity=identity, logical=i * PAGE,
                               sequence=i + 1, allocation_generation=1, offset=(i + 1) * PAGE)
                               for i in range(count)])

    def cursor(self):
        return dict(identity=self.status['identity'], session=self.session, sequence=self.status['sequence'])

    def write(self, logical, offset):
        self.status['sequence'] += 1
        for page in self.status['pages']:
            if page['logical'] == logical:
                page.update(sequence=self.status['sequence'], offset=offset)
                return
        self.status['pages'].append(dict(identity=self.status['identity'], logical=logical,
            offset=offset, sequence=self.status['sequence'], allocation_generation=1))

    def call(self, operation, **kw):
        self.calls.append(operation)
        if operation == 'prepare':
            assert kw['epoch'] == self.status['identity']['epoch'] + 1
            return {}
        result = copy.deepcopy(self.status)
        result['cursor'] = copy.deepcopy(self.cursor())
        if operation == 'receipt_changes':
            old = kw['cursor']
            reset = (old['session'] != self.session or old['identity'] != self.status['identity']
                     or old['sequence'] > self.status['sequence'])
            result['reset'] = reset
            result['receipt_pages'] = len(result['pages'])
            if not reset:
                result['pages'] = [p for p in result['pages'] if p['sequence'] > old['sequence']]
        else:
            assert operation == 'status'
        self.received.append(len(result['pages']))
        return result


class NoScan(dict):
    def __iter__(self):
        raise AssertionError('epoch scan during incremental poll')
    def items(self):
        raise AssertionError('epoch scan during incremental poll')
    def values(self):
        raise AssertionError('epoch scan during incremental poll')


class ReceiptStagingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patch = mock.patch.object(staging.StagedUpper, '_run', return_value=None)
        patch.start(); self.addCleanup(patch.stop)
        self.memory = legacy.Memory()
        patch = mock.patch.object(staging, 'LIBC', self.memory)
        patch.start(); self.addCleanup(patch.stop)

    def stage(self, count=1024, budget=3 * PAGE):
        service = Service(self.root, count)
        stage = staging.StagedUpper(service, budget=budget)
        self.addCleanup(stage.close)
        return service, stage

    def test_bootstrap_clean_rewrite_zero_and_complete_final_status(self):
        service, stage = self.stage()
        stage._poll()
        stage._poll()
        for _ in range(20):
            service.write(900 * PAGE, 901 * PAGE)
        service.write(PAGE, None)
        stage._poll()
        self.assertEqual(service.received, [1024, 0, 2])
        self.assertEqual(stage.warm_offsets, {PAGE, 3 * PAGE, 4 * PAGE})
        status = stage.finalize()
        self.assertEqual(stage.latest, {p['logical']: p for p in status['pages']})
        self.assertEqual(stage.metrics['received_receipts'], 1026)
        self.assertEqual(service.received[-1], 0, 'final fence must not resend unchanged receipts')
        self.assertEqual(stage.metrics['incremental_polls'], 3)
        self.assertEqual(service.calls.count('prepare'), 1)
        self.assertLessEqual(self.memory.peak, stage.budget)

    def test_empty_and_stable_slot_polls_never_scan_epoch_metadata(self):
        service, stage = self.stage(8192)
        stage._poll()
        stage.latest = NoScan(stage.latest)
        stage.offset_owners = NoScan(stage.offset_owners)
        with mock.patch.object(staging.os, 'open', side_effect=AssertionError('clean poll opened upper')):
            stage._poll()
        service.write(4096 * PAGE, 4097 * PAGE)
        stage._poll()
        self.assertEqual(service.received, [8192, 0, 1])
        self.assertEqual(stage.metrics['receipt_pages'], 8192)

    def test_epoch_and_process_restart_force_complete_reset_and_prepare(self):
        service, stage = self.stage(8)
        stage._poll()
        service.change_epoch(2, 3)
        stage._poll()
        self.assertEqual(len(stage.latest), 3)
        service.session = 'restarted'
        service.status['pages'].pop()
        service.status['sequence'] = 1
        for page in service.status['pages']:
            page['sequence'] = 1
        stage._poll()
        self.assertEqual(len(stage.latest), 2)
        self.assertEqual(stage.metrics['cursor_resets'], 2)
        self.assertEqual(service.calls.count('prepare'), 3)
        self.assertEqual(stage.finalize()['pages'], service.status['pages'])

    def test_restart_between_last_poll_and_final_status_resets_stale_receipts(self):
        service, stage = self.stage(8)
        stage._poll()
        service.session = 'restarted'
        service.status['pages'] = service.status['pages'][:3]
        result = stage.finalize()
        self.assertEqual(len(result['pages']), 3)
        self.assertEqual(len(stage.latest), 3)
        self.assertEqual(service.calls.count('prepare'), 2)

    def test_cold_receipt_conflict_and_missing_final_receipt_are_rejected(self):
        service, stage = self.stage(8)
        stage._poll()
        service.write(7 * PAGE, PAGE)
        with self.assertRaisesRegex(ValueError, 'overlapping page'):
            stage._poll()
        service.status['pages'][-1]['offset'] = 8 * PAGE
        service.status['pages'].pop()
        with self.assertRaisesRegex(ValueError, 'incomplete final receipt'):
            stage.finalize()

    def test_incremental_count_and_cursor_cannot_skip_receipts(self):
        service, stage = self.stage(8)
        stage._poll()
        original = service.call
        def bad_count(*args, **kw):
            result = original(*args, **kw)
            result['receipt_pages'] += 1
            return result
        with mock.patch.object(service, 'call', side_effect=bad_count):
            with self.assertRaisesRegex(ValueError, 'incomplete incremental receipt'):
                stage._poll()
        def backwards(*args, **kw):
            result = original(*args, **kw)
            result['sequence'] = result['cursor']['sequence'] = 0
            return result
        with mock.patch.object(service, 'call', side_effect=backwards):
            with self.assertRaisesRegex(ValueError, 'moved backwards'):
                stage._poll()

    def test_zero_budget_still_checks_all_changed_receipts(self):
        service, stage = self.stage(32, budget=0)
        stage._poll()
        service.write(31 * PAGE, 1000000 * PAGE)
        with self.assertRaisesRegex(ValueError, 'exceeds upper file'):
            stage._poll()
        self.assertFalse(self.memory.maps)
        self.assertFalse(stage.cold_heap)
        self.assertEqual(len(stage.offset_owners), 32)

    def test_reallocation_heaps_remain_bounded_and_prefix_correct(self):
        service, stage = self.stage(5)
        stage._poll()
        for turn in range(5000):
            service.write(0, None if turn % 2 == 0 else (20 + turn) * PAGE)
            stage._poll()
            self.assertEqual(stage.warm_offsets, set(sorted(stage.offset_owners)[:3]))
            self.assertLessEqual(len(stage.cold_heap), 2 * len(stage.offset_owners) + 70)
            self.assertLessEqual(len(stage.warm_heap), 70)
        self.assertLessEqual(self.memory.peak, stage.budget)
        stage.close()
        self.assertFalse(self.memory.maps)


if __name__ == '__main__':
    unittest.main(verbosity=2)
