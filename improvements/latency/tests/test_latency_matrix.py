"""Checks on published cold repeats, new metrics and matched VMM identity."""
from pathlib import Path

import pytest

from evaluation.workloads.runner.backends import READAROUND_BUILD, STREAM_BUILD
from evaluation.workloads.runner.vm.host_source import check_base_policy
from improvements.latency.scripts.audit import METRICS, SWEEPS, compare
from improvements.latency.scripts.history import ORIGINAL, rows, summary
from improvements.latency.scripts.matrix import order
from improvements.stream.scripts.prepare import compare_vmm

OUT = Path(__file__).resolve().parents[1] / "results"


def test_replay_denominators_and_direction():
    runs = rows(OUT / "runs.csv")
    assert [(r["policy"], r["round"], r["graph"], r["arm"]) for r in runs] == [
        (policy, rnd, g, "I" if a == "C" else a) for policy, rnd in SWEEPS for _, g, a in order(rnd)]
    assert len({r["result_sha256"] for r in runs}) == 24
    assert len({r["build"] for r in runs}) == 2
    for r in runs:
        assert int(r["precheck_intervals"]) >= 20
        assert r["page_cache_available"] == "1"
        assert (r["tool_count"], r["restore_count"]) == ("12", "11")
        assert r["checkpoint_count"] == ("7" if r["graph"].endswith("patr") else "4")
        assert float(r["restore_sum_ms"]) == pytest.approx(
            3 * float(r["prefix_restore_mean_ms"]) + 8 * float(r["child_restore_mean_ms"]), abs=6e-6)
        for group in ("prefix", "child"):
            assert (0 < float(r[group + "_restore_request_ms"]) + float(r[group + "_restore_reconnect_ms"])
                    <= float(r[group + "_restore_mean_ms"]))
        assert float(r["page_cache_gib_s"]) == pytest.approx(
            float(r["file_gib_s"])-float(r["shmem_gib_s"]), abs=2e-6)
        for key in METRICS:
            r[key] = float(r[key])
    pairs, overall = compare(runs)
    for name, expected in (("pairs", pairs), ("summary", overall)):
        for x, y in zip(rows(OUT / (name + ".csv")), expected, strict=True):
            for key, v in y.items():
                if isinstance(v, float):
                    assert float(x[key]) == pytest.approx(v, abs=0.0002)
                else:
                    assert x[key] == str(v)


def test_original_receipts_join_one_to_one():
    data = rows(OUT / "epcc.csv")
    original = {r["result_sha256"]: r for r in rows(ORIGINAL)}
    for new in data:
        old = original.pop(new["result_sha256"])
        assert all(old[k] == new[k] for k in ("round", "graph", "arm"))
        for quantity, count, prev in (("checkpoint", int(old["saves"]), "snapshot"), ("restore", 11, "fork")):
            assert float(new[quantity+"_mean_ms"]) * count == pytest.approx(float(old[prev+"_sum_ms"]), abs=7e-6)
    assert not original and [row["pairs"] for row in summary(data)] == [36, 12, 48]


def test_only_vmm_can_change_and_policy_is_observed():
    old = dict(standard_kvm=dict(build=STREAM_BUILD, stream=True), optimization_inputs={}, parent_build_id="p",
               artifacts=dict(firecracker=dict(sha256="a"), kernel=dict(sha256="k")))
    new = dict(old, standard_kvm=dict(old["standard_kvm"], build=READAROUND_BUILD, readaround=True),
               artifacts=dict(old["artifacts"], firecracker=dict(sha256="b")))
    compare_vmm(old, new)
    new["artifacts"]["kernel"] = dict(sha256="unexpected")
    with pytest.raises(ValueError, match="VMM"):
        compare_vmm(old, new)
    sequential = dict(base_normal=0, base_sequential=1, base_failed=0)
    check_base_policy(READAROUND_BUILD, sequential)
    for build, counters in ((STREAM_BUILD, sequential), (READAROUND_BUILD, dict(sequential, base_failed=1)),
                            (READAROUND_BUILD, dict(base_normal=1, base_failed=0))):
        with pytest.raises(ValueError, match="readahead"):
            check_base_policy(build, counters)
