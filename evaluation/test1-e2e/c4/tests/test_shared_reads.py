"""One independent full trial. Historical comparisons keep their original checks."""
from importlib import import_module
from types import SimpleNamespace

import pytest

from evaluation.workloads.common.replay import cost
from evaluation.workloads.tasks.c4.shared_reads import DIGEST, GROUP, LABEL, authorize


def test_trial_excludes_unrelated_replays(tmp_path):
    graph = dict(digest=DIGEST, task="c4", strategy="rollout-bpo")
    batch = tmp_path / GROUP
    options = dict(replay=tmp_path / "frozen" / (LABEL + ".json"), target=batch / "target.json",
                   out=batch / "replay" / LABEL / "C", cap=12, arm="C", handoff="indexed")
    for edit in (dict(arm="S"), dict(cap=11), dict(handoff="indexed-only"), dict(target=tmp_path / "target.json")):
        with pytest.raises(ValueError, match="separate full"):
            authorize(SimpleNamespace(**(options | edit)), graph)
    for edit in (dict(task="maven"), dict(strategy="rollout-single"), dict(digest="0" * 64)):
        with pytest.raises(ValueError, match="separate full"):
            authorize(SimpleNamespace(**options), graph | edit)
    with pytest.raises(ValueError, match="not a shared reader"):
        cost.report(tmp_path, batch, LABEL, "S", graph, "r1", "D", shared_reads=True)


def test_signatures_distinguish_layer_changes(monkeypatch):
    trial = import_module("evaluation.test1-e2e.c4.scripts.shared_reads")
    monkeypatch.setattr(trial.prepare, "recipe", lambda spec, manifest: {"image": spec})

    def signature(directory, image="old", layer="a", size=100):
        files = [dict(path=f"{directory}/sha256-{layer}/overlaybd.commit", shared=True, size=size),
                 dict(path=f"{directory}/base.data", shared=True, size=42)]
        return trial.signature(dict(files=files, spec=image), {})

    assert signature("a") == signature("b")
    for edit in (dict(image="other"), dict(layer="b"), dict(size=99)):
        assert signature("a") != signature("b", **edit)


@pytest.mark.parametrize("features", [
    ("native_ra",), ("native_ra", "light_read"), ("native_ra", "light_read", "free_report"),
    ("native_ra", "light_read", "free_report", "live_report"),
    ("native_ra", "light_read", "free_report", "live_report", "batched_report"),
    ("dax_readahead",), ("dax_readahead", "dax_scan")])
def test_readahead_requires_matching_trial_target_and_feature(tmp_path, monkeypatch, features):
    import json
    from itertools import product
    from IDAX_sandbox.scripts.build_manifest import build_identity
    from evaluation.setup.experiment import readiness
    from evaluation.workloads.runner.backends import (
        BATCHED_REPORT_BUILD, DAX_RA_BUILD, DAX_SCAN_BUILD, LIVE_REPORT_BUILD, FREE_REPORT_BUILD, LIGHT_READ_BUILD, NATIVE_RA_BUILD, SHARED_READ_BUILDS,
    )

    batch = tmp_path / GROUP
    args = SimpleNamespace(replay=tmp_path / "frozen" / (LABEL + ".json"), target=batch / "target.json",
                           out=batch / "replay" / LABEL / "C", cap=12, arm="C", handoff="indexed")
    graph = dict(digest=DIGEST, task="c4", strategy="rollout-bpo")
    checked = []
    monkeypatch.setattr(readiness, "validate_ready", lambda *items: checked.append(items))
    targets = dict(native_ra=NATIVE_RA_BUILD, light_read=LIGHT_READ_BUILD, free_report=FREE_REPORT_BUILD,
                   live_report=LIVE_REPORT_BUILD, batched_report=BATCHED_REPORT_BUILD,
                   dax_readahead=DAX_RA_BUILD, dax_scan=DAX_SCAN_BUILD)
    target = targets[features[-1]]
    for build in SHARED_READ_BUILDS:
        for values in product((False, True), repeat=len(targets)):
            flags = dict(zip(targets, values, strict=True))
            manifest = dict(artifacts={}, standard_kvm=dict(build=build, shared_reads=True, **flags))
            manifest["build_id"] = build_identity(manifest)
            (tmp_path / "manifest.json").write_text(json.dumps(manifest))
            (tmp_path / "shared-reads.json").write_text(json.dumps(dict(build=manifest["build_id"], digest=DIGEST)))
            if build == target and {k for k, v in flags.items() if v} == set(features):
                authorize(args, graph, target)
            else:
                with pytest.raises(ValueError, match="identity changed"):
                    authorize(args, graph, target)
    assert len(checked) == 1 and checked[0][0] == batch and checked[0][-1] == 20


def test_checkpoint_fragment_counts_do_not_sum_common_parent():
    free_blocks = import_module("evaluation.test1-e2e.c4.scripts.readahead").free_blocks
    timing = dict(ram_dirty_bytes=32768, ram_discarded_bytes=24576, ram_zeroed_bytes=16384,
                  ram_stream_bytes=16384)
    snapshots = [dict(kind="SNAPSHOT", branch_id=cut, timing=timing) for cut in ("trunk0", "trunk1")]
    counters = dict(b0p0=4, b0p1=4, trunk2=7, b1p0=7, b1p1=7)
    checks = [dict(kind="VERIFY", branch_id=k, guest_capabilities=dict(checkpoint_small_pages=n))
              for k, n in counters.items()]
    result = dict(guest_capabilities=[dict(checkpoint_small_pages=0)], events=snapshots + checks)
    assert [row["small_pages"] for row in free_blocks(result)] == [4, 3]
    checks[-1]["guest_capabilities"]["checkpoint_small_pages"] = 8
    with pytest.raises(ValueError, match="different checkpoint counters"):
        list(free_blocks(result))


def test_background_reports_preserve_lineage_and_verification_window():
    live_blocks = import_module("evaluation.test1-e2e.c4.scripts.readahead").live_blocks
    events = [dict(kind="VERIFY", branch_id=b, start_ns=10**9, end_ns=3*10**9,
                   guest_capabilities=dict(live_small_pages=i))
              for i, b in enumerate(("trunk2", "b0p0", "b0p1", "b1p0", "b1p1"))]
    result = dict(guest_capabilities=[dict(live_small_pages=0)], events=events)
    assert live_blocks(result)[0] == dict(branch="b0p0", begin_s=1, end_s=3, live_small_pages=1)
    events[2]["branch_id"] = "b0p0"
    with pytest.raises(ValueError, match="invalid live report"):
        live_blocks(result)


def test_terminal_windows_include_finished_guests_until_last_verification():
    terminal = import_module("evaluation.test1-e2e.c4.scripts.readahead").terminal_windows
    origin = 50
    events = [dict(kind="VERIFY", branch_id=b, start_ns=i*10**9, end_ns=(i+5)*10**9)
              for i, b in enumerate(("b0p0", "b0p1", "b1p0", "b1p1"))]
    result = dict(rollout_start_monotonic_ns=origin, events=events)
    samples = [dict(monotonic_ns=origin+i*10**9, memory_current=(1 if i < 5 else 2)*2**30,
                    memory_stat=dict(anon=2**30, file=0, kernel=0, file_mapped=0, file_dirty=0, shmem=0))
               for i in range(10)]
    first, tail = terminal("live", "hash", result, samples)
    assert (first["begin_s"], first["end_s"], first["sampled_max_mib"]) == (3, 5, 1024)
    assert (tail["begin_s"], tail["end_s"], tail["sampled_max_mib"]) == (5, 8, 2048)
    assert tail["gib_s"] == 6
