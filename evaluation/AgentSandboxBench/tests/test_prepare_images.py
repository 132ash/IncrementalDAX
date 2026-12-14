"""Exercise both image formats and strict reuse with fake services on a temporary mount."""
import asyncio
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.rollout import prepare_images
from evaluation.rollout.backends import MAIN_BACKENDS, get_profile
from evaluation.rollout.runtime import load_asb_runtime, resolve_target, service_environment
from IDAX_sandbox.scripts import configure


runtime = load_asb_runtime()
A, C = MAIN_BACKENDS
HF, C4 = "hf-model-inference", "reshard-c4-data"


class PrepareImagesTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.cache = self.root / "cache"
        self.target = dict(idax_root=str(self.root), image_cache_root=str(self.cache),
                           require_prepared=True, drop_host_caches=True)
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

    def invoke(self, *options):
        out = io.StringIO()
        with redirect_stdout(out):
            prepare_images.main(["--target", str(self.path), "--task", HF, *options])
        return json.loads(out.getvalue())["prepared"]

    def test_independent_preparations_match_single_campaign_keys(self):
        rows = self.invoke("--task", C4)
        self.assertEqual(self.starts, [A, C, A, C])
        self.assertEqual([row["tasks"] for row in rows], [[HF], [HF], [C4], [C4]])
        self.assertTrue(all(not row["reused"] for row in rows))
        for row in rows:
            root = Path(row["root"])
            self.assertTrue((root / "service/image-cache/commits/layer/overlaybd.commit").exists())
            self.assertEqual((root / "native-cache/base-test/base.data").is_file(), row["backend"] == C)
        self.starts.clear()
        checked = self.invoke("--task", C4, "--check")
        self.assertEqual(self.lock.call_count, 1)
        self.assertEqual([r["root"] for r in rows], [r["root"] for r in checked])
        self.assertTrue(all(r["reused"] for r in checked + self.invoke("--task", C4)))
        self.assertFalse(self.starts)

    def test_strict_miss_never_creates_an_image_or_starts_a_service(self):
        target = resolve_target(A, self.target)
        spec = dict(task_id=HF, image=prepare_images.load_tasks()[HF]["image"])
        with self.assertRaisesRegex(ValueError, "require_prepared: missing cache"):
            asyncio.run(runtime.ensure_prepared_image_caches(target, get_profile(A), target["kernel_profile"],
                                                              [dict(spec=spec)], self.root))
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.starts)
        for invalid in ("false", 0, None):
            with self.assertRaisesRegex(ValueError, "require_prepared"):
                resolve_target(A, dict(self.target, require_prepared=invalid))
        self.assertIs(resolve_target(A, dict(idax_root=str(self.root)))["require_prepared"], False)

    def test_stale_flush_evidence_requires_an_explicit_refresh(self):
        self.invoke()
        self.starts.clear()
        pointer, = (self.cache / C).glob("*.json")
        receipt = json.loads(pointer.read_text())
        receipt["flush_audits"][0]["boot_id"] = "previous-boot"
        pointer.write_text(json.dumps(receipt))
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            self.invoke("--check")
        self.assertIn("outdated FLUSH", err.getvalue())
        self.assertFalse(self.starts)
        rows = self.invoke()
        self.assertEqual(self.starts, [C])
        self.assertNotEqual(receipt["root"], rows[1]["root"])

    def test_combined_and_individual_caches_are_distinct(self):
        rows = self.invoke("--task", C4, "--combined")
        self.assertEqual(self.starts, [A, C])
        self.assertTrue(all(len(row["images"]) == 2 for row in rows))
        self.starts.clear()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.invoke("--check")
        self.assertFalse(self.starts)

    def test_strict_replay_distinguishes_extra_image_conversions_from_snapshots(self):
        row = self.invoke()[0]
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

    def test_missing_flush_evidence_does_not_publish_a_cache(self):
        with (patch.object(runtime, "audit_flush", return_value=dict(reason="unavailable")),
              redirect_stderr(io.StringIO()), self.assertRaises(SystemExit)):
            self.invoke()
        self.assertEqual(self.starts, [A, C])
        self.assertTrue(list((self.cache / A).glob("*.json")))
        self.assertFalse(list((self.cache / C).glob("*.json")))
        self.assertTrue(list((self.cache / C).glob("*/preparation-cleanup.json")))

    def test_image_gc_uses_upstream_cadence_and_logging_is_audit_only(self):
        for backend in MAIN_BACKENDS:
            config = configure.render_config(backend, self.root / "manifest", self.root / backend)
            self.assertEqual(config["image"]["cache"]["gc"],
                             dict(enabled=True, interval_secs=1800, min_age_secs=600))
        profile = get_profile(C)
        args = (9000, "test", self.root, self.root)
        env = service_environment(profile, *args)
        self.assertEqual(env["IDAX_IMAGE_GC"], "on")
        self.assertNotIn("IDAX_GC_TRACE", env)
        profile["env"]["IDAX_NATIVE_GC_TRACE"] = "audit"
        self.assertIn("IDAX_GC_TRACE", service_environment(profile, *args))
