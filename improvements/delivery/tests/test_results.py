"""Check paired inputs and recombine the disjoint rollout windows."""
import json
from math import isclose
from pathlib import Path

from evaluation.workloads.runner.policy import DELIVERY
from evaluation.workloads.runner.run import read_graph


def test_delivery_reconciles_the_full_graph_and_both_children_per_cut():
    rows = json.loads((Path(__file__).parents[1] / "results/runs.json").read_bytes())
    assert [(r["round"], r["arm"]) for r in rows] == [("r1", "S"), ("r1", "I"), ("r2", "I"), ("r2", "S")]
    assert {r["digest"] for r in rows} == {read_graph(DELIVERY)["digest"]}
    assert len({r["result_sha256"] for r in rows}) == len(rows)
    for r in rows:
        assert all(r[k] == rows[0][k] for k in ("build", "backing", "artifacts"))
        assert (r["passed"], r["calls"], r["cap_hits"], r["oom"]) == (4, 20, 0, 0)
        assert r["consumers"].keys() == r["artifacts"].keys() == {
            "alpha-publish", "alpha-restore", "beta-publish", "beta-restore"}
        for parent in ("alpha", "beta"):
            assert r["artifacts"][parent + "-restore"] == {"files": 9898, "bytes": 817461269}
        cuts = r["cuts"]
        assert r["candidate_ram_mib"] == cuts["alpha"]["ram_mib"] + cuts["beta"]["ram_mib"]
        assert r["ram_mib"] == r["candidate_ram_mib"] + cuts["setup"]["ram_mib"]
        stages = r["stages"]
        assert set(stages) == {"setup", "develop", "save_and_retire", "delivery"}
        assert isclose(sum(s["seconds"] for s in stages.values()), r["seconds"])
        assert isclose(sum(s["seconds"] * s["avg_gib"] for s in stages.values()), r["gib_s"])
        assert max(cuts[n]["snapshot_ms"] for n in ("alpha", "beta")) <= r["candidate_save_span_ms"]
        assert r["candidate_save_span_ms"] <= stages["save_and_retire"]["seconds"] * 1000


def test_manifest_sample_filters_prefetch_modified_and_unread_sources():
    from improvements.delivery.scripts.pages import active_frames, copies_only

    rows = [("D", (1, 1), 0, 4096, tag, True) for tag in (1, 2, 3)]
    assert list(copies_only(rows)) == rows[:1]
    keys = [(3, 4, i) for i in range(3)]
    sources = {(1, 2, i * 4096): key for i, key in enumerate(keys)}
    frames = [[*src, i + 1] for i, src in enumerate(sources)]
    state = dict(dax=set(keys[:2]), modified={keys[1]})
    assert active_frames(state, {}, sources, frames) == {keys[0]: 1}


def test_diagnostic_denominators_match_the_timed_offerings():
    folder = Path(__file__).parents[1] / "results"
    runs = json.loads((folder / "runs.json").read_bytes())
    probes = json.loads((folder / "pages.json").read_bytes())
    assert [r["arm"] for r in probes] == ["S", "I"]
    assert len({r["result_sha256"] for r in runs + probes}) == 6
    assert len({(r["digest"], r["build"]) for r in runs + probes}) == 1
    assert len({f["module"] for r in probes for f in r["families"].values()}) == 1
    for r in probes:
        assert set(r["families"]) == {"alpha", "beta"}
        for name, row in r["families"].items():
            counts = row["parent"]
            assert counts["eligible"] == counts["ordinary"] + counts["evicted"] + counts["unknown"]
            assert counts["written"] == counts["eligible"] + counts["tail"] + counts["excluded"]
            assert row["both"] <= counts["eligible"]
            assert counts["eligible"] == runs[0]["artifacts"][name + "-publish"]["bytes"] // 4096
            assert row["both"] <= min(t["demand"] for t in row["tools"].values())
            assert row["refilled_after_cut"] <= row["both_refilled"] <= row["both"]
            assert row["dax_from_missing"] <= min(row["both_dax"], row["both_missing_at_cut"])
            assert row["dax_missing_sample"]["pages"] <= row["dax_from_missing"]
            assert row["refilled_after_cut_sample"]["pages"] <= row["refilled_after_cut"]
            for k in ("at_manifest", "inherited", "refilled", "refilled_after_cut_sample", "dax", "dax_missing_sample"):
                sample = row[k]
                assert sample["same"] + sample["distinct"] + sample["unknown"] == sample["pages"]
                assert sample["pages"] <= row["at_manifest"]["pages"] <= row["both"]
