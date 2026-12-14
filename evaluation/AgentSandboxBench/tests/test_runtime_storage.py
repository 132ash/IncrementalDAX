"""Mount selection, evidence and reserve checks without a service or a VM."""
import argparse
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parents[1] / "scripts")]
from evaluation.rollout.backends import MAIN_BACKENDS
from evaluation.rollout.comparison import mismatch
from evaluation.rollout.events import load_campaign
from evaluation.rollout.matrix import campaign_cases, campaign_workload, target_identity, validate_receipt
from evaluation.rollout.runtime import resolve_target, storage_layout
from evaluation.rollout.vm.diagnostics import diagnostic_args, diagnostic_target, smoke_campaign
from evaluation.AgentSandboxBench.tests.test_campaign_comparison import sample
import evaluation_runtime as runtime
from run_evaluation_matrix import main

A, C = MAIN_BACKENDS
SMOKE = ROOT / "evaluation/workloads/campaigns/offline-smoke/campaign.json"


class StorageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.meta, _ = load_campaign(SMOKE)
        self.target = dict(idax_root=str(self.root), runtime_root=str(self.root / "runs"),
                           image_cache_root=str(self.root / "prepared"))

    def test_vm_diagnostics_use_offline_fixture_and_never_drop_host_caches(self):
        self.assertEqual(smoke_campaign(), self.meta)
        target = self.root / "target.json"
        target.write_text(json.dumps(dict(drop_host_caches=True, a_direct_io=False,
                                          backends={A: dict(a_direct_io=True), C: dict(drop_host_caches=True)})))
        options = ["--target", str(target), "--output", str(self.root), "--a-damon", "off"]
        args = diagnostic_args(argparse.ArgumentParser(), backends=(A, C, A), argv=options)
        self.assertEqual(args.backends, [A, C, A])
        with patch("evaluation.rollout.vm.diagnostics.resolve_target", side_effect=lambda name, cfg: cfg):
            a, c = (diagnostic_target(args, name) for name in (A, C))
        self.assertTrue(a["a_direct_io"])
        self.assertFalse(a["a_damon"])
        self.assertFalse(c["a_direct_io"])
        self.assertFalse(a["drop_host_caches"] or c["drop_host_caches"])
        self.assertTrue(args.target["drop_host_caches"])

    def test_plan_checks_storage_without_creating_roots(self):
        target = self.root / "target.json"
        target.write_text(json.dumps(self.target))
        self.assertEqual(main(["--campaign", str(SMOKE), "--target", str(target),
                               "--output", str(self.root)]), 0)
        plan = json.loads((self.root / "plan.json").read_text())
        self.assertEqual({case["backend"] for case in plan["cases"]}, {A, C})
        for case in plan["cases"]:
            storage = case["storage"]
            self.assertEqual(storage["runtime"], storage["image_cache"])
            self.assertTrue(storage["runtime"]["filesystem"])
            self.assertRegex(storage["runtime"]["device"], r"^\d+:\d+$")
        self.assertFalse((self.root / "runs").exists())
        self.assertFalse((self.root / "prepared").exists())

    def test_mount_mismatch_including_bind_mount(self):
        first = dict(device="8:1", filesystem="ext4")
        other = dict(device="8:2", filesystem="ext4")
        for volume in (other, first):
            with patch("evaluation.rollout.vm.target._volume", side_effect=[(1, first), (2, volume)]):
                with self.assertRaisesRegex(ValueError, "share one filesystem"):
                    storage_layout(A, self.target)
        with patch("evaluation.rollout.vm.target._volume", return_value=(1, first)):
            planned = storage_layout(A, self.target)
        with patch("evaluation.rollout.vm.target._volume", return_value=(2, other)):
            with self.assertRaisesRegex(ValueError, "changed after planning"):
                storage_layout(A, planned)

    def test_default_identity_stable_and_alternate_device_distinct(self):
        legacy = dict(idax_root=str(self.root))
        with patch("evaluation.rollout.vm.target.IMAGE_CACHE", self.root / "prepared"):
            explicit = storage_layout(A, dict(self.target, runtime_root=self.root / "runtime"))
            self.assertEqual(explicit, storage_layout(A, legacy))
            self.assertEqual(target_identity(A, legacy, self.meta), target_identity(A, explicit, self.meta))
            self.assertEqual(campaign_cases(self.meta, [A], 1),
                             campaign_cases(self.meta, [A], 1, targets={A: explicit}))
        first = storage_layout(A, self.target)
        with patch("evaluation.rollout.vm.target._volume", return_value=(7, dict(device="8:5", filesystem="xfs"))):
            second = storage_layout(A, self.target)
        self.assertNotEqual(target_identity(A, first, self.meta), target_identity(A, second, self.meta))
        left, right = sample(A, storage=first["storage"]), sample(C, storage=second["storage"])
        self.assertIn("devices", mismatch(left, right, "system"))
        self.assertIsNone(mismatch(left, dict(right, storage=first["storage"]), "system"))
        self.assertIn("hosts", mismatch(left, dict(right, host_id="different-host"), "system"))
        with self.assertRaisesRegex(ValueError, "storage"):
            validate_receipt(left, dict(left, storage=second["storage"]))

    async def test_case_uses_selected_runtime_before_any_service_launch(self):
        manifest = dict(build_id="build", expected_release_prefix="guest", envd_version="version",
                        tools_version="tools", artifacts={k: dict(path=k, sha256="f" * 64) for k in ("kernel", "server", "aenv")})
        with (patch("IDAX_sandbox.scripts.configure.load_manifest", return_value=manifest),
              patch.object(runtime, "writer_lock", return_value=nullcontext()),
              patch.object(runtime, "ksm_lease", return_value=nullcontext({})),
              patch.object(runtime, "load_kernel_profile", return_value={"sha256": None}),
              patch.object(runtime.shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
              patch.object(runtime.ServiceSession, "start") as launch):
            target = resolve_target(A, self.target)
            result = await runtime.run_case(dict(backend=A), campaign_workload(self.meta), dict(mode="campaign"),
                                            target, self.root / "output", engine_factory=object)
            launch.assert_not_called()
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("reserve reached during image preparation", result["error"])
        self.assertEqual(result["storage"], target["storage"])
        self.assertEqual(len(list((self.root / "runs" / A).glob("*/service-cleanup.json"))), 1)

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
