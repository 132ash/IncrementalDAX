#!/usr/bin/env python3
"""Exercise bounded prewarming, full receipt validation and mapping cleanup."""
import copy
import ctypes
import errno
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'linux/qemu'))
import staging

PAGE = 4096


class Service:
    def __init__(self, path, offsets, epoch=1):
        path.write_bytes(b'H' * PAGE + b'D' * (32 * PAGE))
        stat = path.stat()
        identity = dict(device=stat.st_dev, inode=stat.st_ino, epoch=epoch)
        self.status = dict(path=str(path), identity=identity, sequence=1,
                           pages=[dict(identity=identity, logical=i * PAGE,
                                       sequence=1, offset=offset)
                                  for i, offset in enumerate(offsets)])
        self.prepares = []

    def call(self, command, **kwargs):
        if command == 'prepare':
            self.prepares.append(kwargs['epoch'])
            return {}
        assert command == 'status'
        return copy.deepcopy(self.status)


class Memory:
    """Record every instant of pin usage, including range replacement."""
    def __init__(self):
        self.maps, self.locked = {}, {}
        self.next_address = 0x100000
        self.peak = 0
        self.fail_map = self.fail_lock = False
        self.fail_lock_after = None

    def mmap(self, _address, length, _prot, _flags, _fd, offset):
        if self.fail_map:
            ctypes.set_errno(errno.ENOMEM)
            return ctypes.c_void_p(-1).value
        address = self.next_address
        self.next_address += length + PAGE
        self.maps[address] = (offset, length)
        return address

    def mlock(self, address, length):
        if self.fail_lock or (self.fail_lock_after is not None and
                              len(self.locked) >= self.fail_lock_after):
            ctypes.set_errno(errno.ENOMEM)
            return -1
        assert self.maps[address][1] == length
        self.locked[address] = length
        self.peak = max(self.peak, sum(self.locked.values()))
        return 0

    def munmap(self, address, length):
        assert self.maps.pop(address)[1] == length
        self.locked.pop(address, None)
        return 0


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        # Drive polls explicitly; lifecycle still starts/joins its real thread.
        patch = mock.patch.object(staging.StagedUpper, '_run', return_value=None)
        patch.start()
        self.addCleanup(patch.stop)
        self.memory = Memory()
        patch = mock.patch.object(staging, 'LIBC', self.memory)
        patch.start()
        self.addCleanup(patch.stop)

    def stage(self, offsets, budget=2 * PAGE, strict=False):
        service = Service(self.root / f'upper-{len(list(self.root.iterdir()))}', offsets)
        stage = staging.StagedUpper(service, budget=budget, strict=strict)
        self.addCleanup(stage.close)
        return service, stage

    def test_prefix_budget_returns_all_receipts_including_zero(self):
        service, stage = self.stage([4 * PAGE, PAGE, 2 * PAGE, None], 2 * PAGE + 123)
        status = stage.finalize()
        self.assertEqual(status, service.status)
        self.assertEqual(stage.latest, {p['logical']: p for p in status['pages']})
        self.assertEqual(set(stage.ranges), {(PAGE, 2 * PAGE)})
        self.assertEqual(stage.metrics['receipt_pages'], 4)
        self.assertEqual(stage.metrics['payload_bytes'], 3 * PAGE)
        self.assertEqual(stage.metrics['warmed_bytes'], 2 * PAGE)
        self.assertEqual(stage.metrics['unwarmed_bytes'], PAGE)
        self.assertEqual(service.prepares, [2])
        self.assertLessEqual(self.memory.peak, stage.budget)

    def test_zero_budget_and_empty_status(self):
        for offsets in ([PAGE, None, 2 * PAGE], []):
            with self.subTest(offsets=offsets):
                service, stage = self.stage(offsets, budget=0)
                self.assertEqual(stage.finalize(), service.status)
                self.assertFalse(stage.ranges)
                self.assertEqual(stage.metrics['warmed_bytes'], 0)
                self.assertEqual(stage.metrics['unwarmed_bytes'], sum(x is not None for x in offsets) * PAGE)
                self.assertEqual(service.prepares, [2] if offsets else [])
        _, stage = self.stage([], budget=0, strict=True)
        self.assertEqual(stage.finalize()['pages'], [])

    def test_strict_budget_rejects_before_any_pin(self):
        for budget in (0, PAGE - 1, PAGE):
            with self.subTest(budget=budget):
                _, stage = self.stage([PAGE, 2 * PAGE], budget=budget, strict=True)
                with self.assertRaisesRegex(ValueError, 'budget exhausted'):
                    stage.finalize()
                self.assertFalse(stage.ranges)
        self.assertEqual(self.memory.peak, 0)

    def test_range_growth_and_replacement_never_exceeds_budget(self):
        service, stage = self.stage([2 * PAGE, 4 * PAGE])
        stage._update(service.call('status'))
        identity = service.status['identity']
        service.status['pages'] += [dict(identity=identity, logical=i * PAGE,
                                         sequence=1, offset=offset)
                                    for i, offset in ((2, PAGE), (3, 3 * PAGE))]
        stage._update(service.call('status'))
        self.assertEqual(set(stage.ranges), {(PAGE, 2 * PAGE)})
        service.status['pages'][0].update(offset=None, sequence=2)
        self.assertEqual(stage.finalize(), service.status)
        self.assertEqual(set(stage.ranges), {(PAGE, PAGE), (3 * PAGE, PAGE)})
        self.assertEqual(self.memory.peak, 2 * PAGE)
        self.assertEqual(stage.metrics['peak_locked_bytes'], self.memory.peak)
        self.assertEqual(service.prepares, [2])
        stage.close()
        self.assertFalse(self.memory.maps)
        self.assertFalse(self.memory.locked)

    def test_epoch_change_releases_old_mappings_and_receipts(self):
        service, stage = self.stage([PAGE, 2 * PAGE])
        stage._update(service.call('status'))
        replacement = Service(self.root / 'replacement', [3 * PAGE], epoch=2)
        service.status = replacement.status
        self.assertEqual(stage.finalize(), replacement.status)
        self.assertEqual(len(stage.latest), 1)
        self.assertEqual(set(stage.ranges), {(3 * PAGE, PAGE)})
        self.assertEqual(service.prepares, [2, 3])
        self.assertEqual(self.memory.peak, 2 * PAGE)

    def test_cold_receipts_still_validate_every_field(self):
        changes = {
            'another upper': lambda p: p.update(identity=dict(p['identity'], epoch=9)),
            'late receipt': lambda p: p.update(sequence=0),
            'conflicting receipt': lambda p: p.update(offset=4 * PAGE),
            'invalid payload': lambda p: p.update(sequence=2, offset=3 * PAGE + 1),
            'overlapping page': lambda p: p.update(sequence=2, offset=PAGE),
            'duplicate logical': lambda p: p.update(sequence=2, logical=0),
            'exceeds upper file': lambda p: p.update(sequence=2, offset=100 * PAGE),
        }
        for expected, change in changes.items():
            with self.subTest(expected=expected):
                service, stage = self.stage([PAGE, 2 * PAGE, 3 * PAGE], budget=PAGE)
                stage._update(service.call('status'))
                change(service.status['pages'][-1])
                with self.assertRaisesRegex(ValueError, expected):
                    stage.finalize()
                stage.close()

    def test_cold_handoff_still_checks_file_identity_and_complete_set(self):
        service, stage = self.stage([PAGE, 2 * PAGE], budget=0)
        stage._update(service.call('status'))
        service.status['pages'].pop()
        with self.assertRaisesRegex(ValueError, 'incomplete final receipt'):
            stage.finalize()
        service, stage = self.stage([PAGE], budget=0)
        other = self.root / 'other-inode'
        other.write_bytes(b'Z' * (2 * PAGE))
        service.status['path'] = str(other)
        with self.assertRaisesRegex(ValueError, 'upper identity changed'):
            stage.finalize()

    def test_optional_map_and_lock_failure_keeps_complete_cold_status(self):
        for failure in ('fail_map', 'fail_lock'):
            with self.subTest(failure=failure):
                setattr(self.memory, failure, True)
                service, stage = self.stage([PAGE, 2 * PAGE])
                self.assertEqual(stage.finalize(), service.status)
                self.assertEqual(stage.metrics['warmed_bytes'], 0)
                self.assertEqual(stage.metrics['unwarmed_bytes'], 2 * PAGE)
                self.assertEqual(stage.metrics['warmup_failures'], 1)
                self.assertFalse(self.memory.maps)
                _, strict = self.stage([PAGE], strict=True)
                with self.assertRaises(OSError):
                    strict.finalize()
                self.assertFalse(self.memory.maps)
                setattr(self.memory, failure, False)

    def test_invalid_budget_rejected_without_starting_worker(self):
        for budget in (-1, 1.5, None):
            with self.subTest(budget=budget):
                with self.assertRaisesRegex(ValueError, 'invalid upper warmup budget'):
                    staging.StagedUpper(None, budget=budget)

    def test_strict_partial_lock_failure_accounts_and_releases_earlier_pin(self):
        self.memory.fail_lock_after = 1
        _, stage = self.stage([PAGE, 3 * PAGE], strict=True)
        with self.assertRaises(OSError):
            stage.finalize()
        self.assertEqual(stage.metrics['peak_locked_bytes'], PAGE)
        self.assertEqual(self.memory.peak, PAGE)
        stage.close()
        self.assertFalse(self.memory.maps)
        self.assertFalse(self.memory.locked)


class RealMemoryTests(unittest.TestCase):
    def test_actual_mmap_mlock_contents_and_release(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Path(directory) / 'upper', [PAGE, 2 * PAGE, 3 * PAGE])
            stage = staging.StagedUpper(service, budget=2 * PAGE, strict=False)
            try:
                self.assertEqual(stage.finalize(), service.status)
                self.assertEqual(stage.metrics['warmed_bytes'], 2 * PAGE)
                self.assertEqual(stage.metrics['unwarmed_bytes'], PAGE)
                self.assertEqual(stage.metrics['peak_locked_bytes'], 2 * PAGE)
                self.assertEqual(ctypes.string_at(next(iter(stage.ranges.values())), 16), b'D' * 16)
            finally:
                stage.close()
            self.assertFalse(stage.ranges)


if __name__ == '__main__':
    unittest.main(verbosity=2)
