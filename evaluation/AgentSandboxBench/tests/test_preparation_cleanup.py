"""Exercise preparation teardown with temporary directories and no running service."""
import asyncio
import errno
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[3]), str(Path(__file__).resolve().parents[1] / "scripts")]
import evaluation_runtime as runtime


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
