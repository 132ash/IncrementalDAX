"""Replay resource variants keep the original graph and its cache keys."""
import asyncio
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from evaluation.workloads.inputs import workload
from evaluation.workloads.common.graphs.rollout_inventory import registration
from evaluation.workloads.runner import host
from evaluation.workloads.tests.cli import RUN
from evaluation.workloads.runner.vm.damon import GuestChecks, boot_args

WAKE = ("--standard-batched-report", "buffered", "--guest-expedited")


def test_reject_invalid_guest_before_creating_batch(tmp_path):
    batch = tmp_path / "bad"
    for size in ("1x768", "2x4096", "1x4096x"):
        result = subprocess.run([RUN, "init", batch, "--guest", size, *WAKE], capture_output=True)
        assert result.returncode == 2 and not batch.exists()


def test_rollout_registration_sampling_and_replay_share_the_guest(tmp_path, monkeypatch):
    prepare = AsyncMock(return_value=dict(root=tmp_path, spec={}, files=[]))
    runtime = SimpleNamespace(load_kernel_profile=lambda _: {}, ensure_prepared_image_caches=prepare)
    monkeypatch.setattr(host, "load_asb_runtime", lambda: runtime)
    monkeypatch.setattr(host, "resolve_target", lambda _, cfg: dict(cfg, kernel_profile={}))
    entry = registration(pilot="c4", batch_id="f"*32)[0]
    for name, arm, flags in (("upstream", "A", []),
                             ("seed", "S", ["--standard-batched-report", "buffered", "--guest-expedited"])):
        folder = tmp_path / name
        subprocess.run([RUN, "init", folder, *flags], check=True)
        target = folder / "target.json"
        cfg = json.loads(target.read_bytes())
        assert (cfg["replay_vcpus"], cfg["replay_guest_mib"]) == (1, 4096)
        work, _, _ = asyncio.run(host.ready(target, "c4", arm, rollout=arm == "A", replay=arm != "A"))
        assert work == workload("c4", vcpu=1, memory_mib=4096)
        assert work["input_digest"] == entry["input_digest"]
        assert prepare.await_args.args[3] == [work]

    target = tmp_path / "upstream/target.json"
    cfg = json.loads(target.read_bytes())
    target.write_text(json.dumps(dict(cfg, replay_guest_mib=8192, replay_vcpus=2)))
    with pytest.raises(ValueError, match="1x4096"):
        asyncio.run(host.ready(target, "c4", "A", rollout=True))
    assert prepare.await_count == 2


def test_restore_rejects_resource_drift_with_unchanged_boot_args():
    vm = dict(sandbox_id="child", vcpu=1, memory_mib=4096, cold=False, free_page_reporting=True,
              boot_args=boot_args(4096, expedited=True) + " ip=test")
    fork = dict(kind="FORK", group_id="g", branch_id="p0", parent_branch_id="cut0",
                sandbox_id="child", snapshot_id="saved")

    def restore(actual):
        checks = GuestChecks([actual], [], 4096, False, expedited=True, vcpu=1)
        checks.snapshots["saved"] = (vm, {})
        checks.visit(fork.copy(), record=True)

    restore(vm)
    for change in (dict(vcpu=2), dict(memory_mib=8192)):
        with pytest.raises(ValueError, match="Firecracker"):
            restore(vm | change)
