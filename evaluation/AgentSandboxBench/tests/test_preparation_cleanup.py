"""Exercise preparation teardown with temporary directories and no running service."""
import asyncio
import errno
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[3]), str(Path(__file__).resolve().parents[1] / "scripts")]
import evaluation_runtime as runtime


class UblkCleanupTests(unittest.TestCase):
    def test_diskseq_requires_matching_block_node_and_valid_sysfs_data(self):
        node = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(259, 7))
        device = '/dev/ublkb7'
        files = {Path('/sys/block/ublkb7/dev'): '259:7\n', Path('/sys/block/ublkb7/diskseq'): '42\n'}
        with patch.object(Path, 'lstat', return_value=node), patch.object(Path, 'read_text', lambda path: files[path]):
            self.assertEqual(runtime.ublk_diskseq(device), 42)
            for value in ('0', '-1', 'garbage', '1_2', str(2**64)):
                files[Path('/sys/block/ublkb7/diskseq')] = value
                self.assertIsNone(runtime.ublk_diskseq(device))
            files[Path('/sys/block/ublkb7/diskseq')] = '42'
            node.st_rdev = os.makedev(259, 8)
            self.assertIsNone(runtime.ublk_diskseq(device))
            node.st_mode = stat.S_IFREG
            self.assertIsNone(runtime.ublk_diskseq(device))
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=0)), \
                patch.object(Path, 'read_text', side_effect=PermissionError):
            self.assertIsNone(runtime.ublk_diskseq(device))

    def test_reuse_requires_distinct_generation_for_every_owned_vm(self):
        with tempfile.TemporaryDirectory() as tmp, patch('sandbox_runtime_monitor.RuntimeMonitor'):
            path = Path(tmp) / 'ublkb7'
            path.write_text('untouched')
            for owned, current, reused in (
                ([7], 7, False), ([7], 8, True), ([7, 9], 7, False), ([7, 9], 9, False),
                ([7, 9], 11, True), ([7, None], 11, False), ([None], 8, False), ([7], None, False),
            ):
                with self.subTest(owned=owned, current=current), tempfile.TemporaryDirectory() as output:
                    backend = runtime.CommandBackend(SimpleNamespace(target=dict(idax_root=tmp)), Path(output))
                    with patch.object(runtime, 'ublk_diskseq', side_effect=[*owned, current]):
                        for sequence in owned:
                            self.assertEqual(backend.remember_vm_device(str(path)), sequence)
                        receipt = runtime.ublk_cleanup(backend)
                    self.assertEqual(receipt['ublk'], [] if reused else [str(path)])
                    evidence = dict(device=str(path), owned_diskseq=owned, current_diskseq=current)
                    self.assertEqual(receipt['ublk_reused'], [evidence] if reused else [])
                    self.assertEqual(path.read_text(), 'untouched')
            # Metadata alone never proves that a live path has been reassigned.
            with patch.object(runtime, 'ublk_diskseq') as probe:
                receipt = runtime.ublk_cleanup(None, [str(path), str(path.with_name('gone'))])
                self.assertEqual(receipt, dict(ublk=[str(path)], ublk_reused=[]))
                probe.assert_not_called()


class SessionCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.session = runtime.ServiceSession({}, {}, {}, self.root / "prep", purpose="prep")
        self.session.process = Mock()
        self.session.process.poll.return_value = 0
        self.group = self.session.cgroup = self.root / "cgroup"
        self.group.mkdir()
        info = self.group.stat()
        self.session.created_cgroup = (info.st_dev, info.st_ino)
        self.seed = self.session.output / "service/secrets/sandbox-access-token-hash-seed"
        self.seed.parent.mkdir(parents=True)
        self.seed.write_text("test")

    def test_busy_child_is_retried_before_removing_parent(self):
        child = self.group / "child"
        child.mkdir()
        original = Path.rmdir
        attempts = []

        def remove(path):
            attempts.append(path)
            if len(attempts) == 1:
                raise OSError(errno.EBUSY, "busy")
            original(path)

        with patch.object(Path, "rmdir", remove), patch.object(runtime.time, "sleep"):
            cleanup = self.session.close()
        self.assertEqual(attempts, [child, child, self.group])
        self.assertEqual(cleanup["errors"], [])
        self.assertFalse(self.seed.exists())

    def test_persistent_busy_preserves_error_and_removes_seed(self):
        with patch.object(Path, "rmdir", side_effect=OSError(errno.EBUSY, "busy")) as remove, \
                patch.object(runtime.time, "sleep") as sleep:
            cleanup = self.session.close()
        self.assertEqual(remove.call_count, 6)
        self.assertEqual(sleep.call_count, 5)
        self.assertIn("busy", cleanup["errors"][0])
        self.assertTrue(cleanup["credentials_removed"])
        self.assertFalse(self.seed.exists())
        self.assertEqual(json.loads((self.session.output / "service-cleanup.json").read_text()), cleanup)

    def test_other_errors_are_not_retried(self):
        with patch.object(Path, "rmdir", side_effect=PermissionError("denied")) as remove:
            cleanup = self.session.close()
        remove.assert_called_once()
        self.assertIn("denied", cleanup["errors"][0])
        self.assertFalse(self.seed.exists())

    def test_replaced_group_is_left_alone(self):
        def replace(_):
            self.group.rename(self.root / "old")
            self.group.mkdir()

        with patch.object(Path, "rmdir", side_effect=OSError(errno.EBUSY, "busy")) as remove, \
                patch.object(runtime.time, "sleep", replace):
            cleanup = self.session.close()
        remove.assert_called_once()
        self.assertIn("cgroup identity changed", cleanup["errors"])
        self.assertTrue(self.seed.exists())

    def test_repopulated_group_is_not_retried_or_signalled(self):
        def repopulate(_):
            (self.group / "cgroup.procs").write_text("12345")

        with patch.object(Path, "rmdir", side_effect=OSError(errno.EBUSY, "busy")) as remove, \
                patch.object(runtime.time, "sleep", repopulate), patch.object(runtime.os, "kill") as kill:
            cleanup = self.session.close()
        remove.assert_called_once()
        kill.assert_not_called()
        self.assertEqual(cleanup["processes"], [12345])
        self.assertTrue(self.seed.exists())

    def test_secrets_outside_output_are_untouched(self):
        outside = self.root / "outside"
        self.seed.parent.rename(outside)
        self.seed.parent.symlink_to(outside)
        cleanup = self.session.close()
        self.assertIn("secret path outside owned service", cleanup["errors"])
        self.assertTrue((outside / self.seed.name).exists())


class PreparationFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_preparation_records_reuse_without_ignoring_an_owned_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            device = cache / 'ublkb7'
            device.touch()
            image = 'local/test@sha256:' + 'a'*64
            workload = dict(spec=dict(image=dict(reference=image), task_id='test', memory_mib=1024))

            def start(session):
                session.output.mkdir()
                session.short_path = session.output

            backend = SimpleNamespace(shell=True, vm_evidence=[{}], remember_devices=Mock(),
                                      owned_devices={str(device)}, owned_diskseq={str(device): {7}},
                                      command=AsyncMock(return_value=dict(stdout='00000000-0000-4000-8000-000000000001')))
            with (patch.object(runtime, 'cache_key', return_value=('key', dict(images=[image], conversion_env={}))),
                  patch.object(runtime.ServiceSession, 'start', start),
                  patch.object(runtime.ServiceSession, 'close', side_effect=lambda: dict(processes=[], errors=[])),
                  patch.object(runtime, 'CommandBackend', return_value=backend),
                  patch.object(runtime, 'owned_blocking', new_callable=AsyncMock),
                  patch.object(runtime, 'audit_flush', return_value={}),
                  patch.object(runtime, 'seal_cache', return_value=[]),
                  patch.object(runtime, 'ublk_diskseq', side_effect=[7, 8])):
                args = (dict(image_cache_root=cache), dict(name='test', storage_mode='overlaybd'), {}, [workload], cache)
                with self.assertRaisesRegex(RuntimeError, 'cleanup incomplete'):
                    await runtime.ensure_prepared_image_caches(*args)
                self.assertFalse((cache / 'test/key.json').exists())
                prepared = await runtime.ensure_prepared_image_caches(*args)
            self.assertEqual(prepared['cleanup']['ublk'], [])
            self.assertEqual(prepared['cleanup']['ublk_reused'],
                             [dict(device=str(device), owned_diskseq=[7], current_diskseq=8)])
            self.assertEqual(len(list(cache.rglob('preparation-cleanup.json'))), 2)
            self.assertTrue(device.exists())

    async def prepare(self, failure=None, close_failure=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name)

        def start(session):
            session.output.mkdir()
            if failure is not None:
                raise failure

        receipt = dict(processes=[], errors=["busy"], mounts=["residual"])
        with patch.object(runtime, "cache_key", return_value=("key", dict(images=[], conversion_env={}))), \
                patch.object(runtime.ServiceSession, "start", start), patch.object(runtime, "CommandBackend"), \
                patch.object(runtime.ServiceSession, "close", side_effect=close_failure, return_value=receipt):
            await runtime.ensure_prepared_image_caches(
                dict(image_cache_root=self.cache), dict(name="test"), {}, [], self.cache)

    async def test_cancelled_preparation_keeps_cleanup_receipt_and_original_error(self):
        failure = asyncio.CancelledError("cancelled")
        with self.assertRaises(asyncio.CancelledError) as caught:
            await self.prepare(failure)
        self.assertIs(caught.exception, failure)
        self.assertIn("busy", failure.__notes__[0])
        self.assertIn("residual", failure.__notes__[0])
        receipt = next(self.cache.rglob("preparation-cleanup.json"))
        self.assertEqual(json.loads(receipt.read_text())["mounts"], ["residual"])
        self.assertFalse((self.cache / "test/key.json").exists())

    async def test_close_exception_is_attached_to_preparation_failure(self):
        failure = ValueError("conversion")
        with self.assertRaises(ValueError) as caught:
            await self.prepare(failure, OSError("close failed"))
        self.assertIs(caught.exception, failure)
        self.assertIn("close failed", failure.__notes__[0])

    async def test_cleanup_failure_blocks_publication(self):
        with self.assertRaisesRegex(RuntimeError, "cleanup incomplete"):
            await self.prepare()
        self.assertFalse((self.cache / "test/key.json").exists())

    async def test_separate_runtime_disk_guard_joins_cancelled_operation(self):
        stopped = asyncio.Event()

        async def work():
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        high, low = (SimpleNamespace(free=runtime.RESERVE_BYTES + n) for n in (1, 0))
        with patch.object(runtime.shutil, "disk_usage", side_effect=[high, high, high, low]):
            with self.assertRaisesRegex(RuntimeError, "reserve reached during rollout on runtime"):
                await runtime.within_disk_reserve(work(), ("output", "runtime"), "rollout")
        self.assertTrue(stopped.is_set())
