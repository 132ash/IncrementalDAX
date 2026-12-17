"""Exercise both image formats and strict reuse with fake services on a temporary mount."""
import asyncio
from contextlib import ExitStack, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.backends import MAIN_BACKENDS
from evaluation.workloads.runner.runtime import load_asb_runtime, resolve_target, storage_layout
from IDAX_sandbox.scripts import configure


runtime = load_asb_runtime()
A, C = MAIN_BACKENDS


class PrepareImagesTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.cache = self.root / "cache"
        self.target = dict(idax_root=str(self.root), image_cache_root=str(self.cache),
                           require_prepared=True, drop_host_caches=False, fair=True, branching_zero=True)
        self.path = self.root / "target.json"
        self.path.write_text(json.dumps(self.target))
        self.artifacts = {}
        for key in ("server", "kernel", "aenv", "firecracker", "tools", "uvm-ublk-daemon", "idax-native"):
            file = self.root / key
            file.touch()
            self.artifacts[key] = str(file)

        def artifacts(backend, path):
            return dict(build_id="build-" + backend, expected_release_prefix="6.1.175",
                        envd_version="test", tools_version="test",
                        artifacts={"kernel": {"sha256": sha256(b"").hexdigest()}}), self.artifacts

        stack.enter_context(patch.object(configure, "runtime_artifacts", side_effect=artifacts))
        self.lock = stack.enter_context(patch.object(runtime, "writer_lock", side_effect=nullcontext))
        stack.enter_context(patch.object(runtime.shutil, "disk_usage",
                                         return_value=SimpleNamespace(free=runtime.RESERVE_BYTES + 1)))
        stack.enter_context(patch.object(runtime, "owned_blocking", new_callable=AsyncMock))
        stack.enter_context(patch.object(runtime, "audit_flush", side_effect=self.audit))
        stack.enter_context(patch.object(runtime.ServiceSession, "start", lambda session: self.start(session)))
        stack.enter_context(patch.object(runtime.ServiceSession, "close", return_value=dict(processes=[], errors=[])))
        stack.enter_context(patch.object(runtime, "CommandBackend", side_effect=self.backend))
        self.starts = []

    def start(self, session):
        self.assertEqual(session.purpose, "prep")
        self.assertTrue(session.target["persistent_shell"])
        self.starts.append(session.profile["name"])
        session.output.mkdir()
        session.short_path = session.output

    @staticmethod
    def backend(session, directory):
        async def command(operation, *args):
            if operation == "delete":
                return
            assert operation == "start" and args[0] == "--cold"
            commit = directory / "service/image-cache/commits/layer/overlaybd.commit"
            commit.parent.mkdir(parents=True, exist_ok=True)
            commit.write_bytes(b"layer")
            config = directory / "service/image-cache/configs/image.json"
            config.parent.mkdir(exist_ok=True)
            config.write_text("{}")
            if session.profile["name"] == C:
                base = directory / "native-cache/base-test/base.data"
                base.parent.mkdir(parents=True, exist_ok=True)
                base.write_bytes(b"base")
                (directory / "native-cache/catalog.json").write_text("[]")
            return dict(stdout="00000000-0000-4000-8000-000000000001")

        return SimpleNamespace(shell=True, session=session, command=command, vm_evidence=[{}],
                               remember_devices=Mock(), owned_devices=set())

    @staticmethod
    async def audit(backend, sid, row):
        target = backend.session.target
        if target["backend"] == A:
            return dict(vmm_cache="Unsafe")
        return dict(backend=C, build_id=target["build_id"], scope="preparation",
                    boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                    vmm_cache="Writeback", guest_queue="write back", host_queue="write back",
                    flush_delta=1, synced=["upper.data", "upper.index"])

    def ready(self, arm, *, build=False):
        return asyncio.run(ready(self.path, "django", arm, build=build))[1]["expected_prepared"]

    def test_strict_miss_never_creates_an_image_or_starts_a_service(self):
        with self.assertRaisesRegex(ValueError, "require_prepared: missing cache"):
            self.ready("A")
        self.assertFalse(self.starts)
        for invalid in ("false", 0, None):
            with self.assertRaisesRegex(ValueError, "require_prepared"):
                resolve_target(A, dict(self.target, require_prepared=invalid))
        self.assertIs(resolve_target(A, dict(idax_root=str(self.root)))["require_prepared"], False)

    def test_stale_flush_evidence_requires_an_explicit_refresh(self):
        original = self.ready("C", build=True)
        self.assertEqual(original, self.ready("C"))
        pointer, = (self.cache / C).glob("*.json")
        receipt = json.loads(pointer.read_text())
        receipt["flush_audits"][0]["boot_id"] = "previous-boot"
        pointer.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "outdated FLUSH"):
            self.ready("C")
        self.assertEqual(self.starts, [C])
        self.assertNotEqual(original["root"], self.ready("C", build=True)["root"])

    def test_strict_replay_distinguishes_extra_image_conversions_from_snapshots(self):
        row = self.ready("A", build=True)
        receipt = json.loads((Path(row["root"]) / "prepared.json").read_text())
        output = self.root / "measured"
        installed = runtime.install_cache(receipt, output)
        installed["require_prepared"] = True
        managed = output / "service/snapshot-store/repository/managed-layers/overlaybd.commit"
        managed.parent.mkdir(parents=True)
        managed.touch()
        runtime.validate_installed(installed, output)
        extra = output / "service/image-cache/commits/extra/overlaybd.commit"
        extra.parent.mkdir()
        extra.touch()
        with self.assertRaisesRegex(ValueError, "extra OverlayBD"):
            runtime.validate_installed(installed, output)

    def test_mount_mismatch_including_bind_mount(self):
        first = dict(device="8:1", filesystem="ext4")
        other = dict(device="8:2", filesystem="ext4")
        for volume in (other, first):
            with patch("evaluation.workloads.runner.vm.target._volume", side_effect=[(1, first), (2, volume)]):
                with self.assertRaisesRegex(ValueError, "share one filesystem"):
                    storage_layout(A, self.target)
        with patch("evaluation.workloads.runner.vm.target._volume", return_value=(1, first)):
            planned = storage_layout(A, self.target)
        with patch("evaluation.workloads.runner.vm.target._volume", return_value=(2, other)):
            with self.assertRaisesRegex(ValueError, "changed after planning"):
                storage_layout(A, planned)
