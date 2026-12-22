"""Audit the published tables without mounting images or accessing private guest data."""
from collections import defaultdict
import csv
import gzip
from math import isclose
from pathlib import Path

from evaluation.checkpoint.report import COSTS
from evaluation.checkpoint.run import CAPS, LABELS, PATHS, fragment


def read(name):
    path = Path(__file__).resolve().parents[1] / "results/evidence" / ("handoff_" + name + ".csv")
    with (gzip.open(path.with_suffix(".csv.gz"), "rt") if name == "pages" else path.open()) as stream:
        return list(csv.DictReader(stream))


def test_cost_pairs_and_timing_totals():
    rows = read("controls")
    index = {(r["app"], r["arm"]): r for r in rows}
    assert len(index) == len(rows) == 10
    for app in PATHS:
        group = [index[app, arm] for arm in ("A", "M", "C", "W", "TB")]
        assert {r["graph"] for r in group} == {fragment(app)["digest"]}
        assert len({r["feedback_sha256"] for r in group}) == 1
        assert len({r["image"] for r in group}) == 1
        assert {r["durable_flush"] for r in group[1:]} == {"True"}
        assert group[0]["durable_flush"] == "unknown"
        for r in group:
            assert r["wait"] == "recorded" and r["reclaim"] == "False"
            assert float(r["cap_gib"]) == CAPS[LABELS[app]]
            assert "discard_sample=0" in r["switches"] or r["arm"] == "A"
            cuts = [c for c in read("cuts") if c["case"] == r["case"]]
            assert [c["branch"] for c in cuts] == [p[0] for p in PATHS[app][:2]]
            assert isclose(sum(float(c["create_ms"]) for c in cuts), float(r["create_ms"]), abs_tol=2e-6)
            assert max(float(c["create_ms"]) for c in cuts) == float(r["max_ms"])
            assert isclose(sum(int(c["ram_bytes"]) for c in cuts)/2**20, float(r["ram_mib"]), abs_tol=1e-6)
            assert all(f["first_ms"] for f in read("forks") if f["case"] == r["case"])
    pairs = read("comparisons")
    assert len(pairs) == 2 * 4 * len(COSTS)
    for row in pairs:
        a = index[row["app"], row["reference"]][row["metric"]]
        b = index[row["app"], "TB"][row["metric"]]
        assert row["baseline"] == a and row["value"] == b
        if a and b:
            assert isclose(float(row["delta"]), float(b)-float(a), abs_tol=2e-6)
        else:
            assert not row["delta"] and not row["delta_pct"]


def test_reconcile_targets_and_safety_receipts():
    groups = defaultdict(list)
    for row in read("pages"):
        assert {"gpa", "sector", "ino", "ram_sha256", "original_sha256"}.isdisjoint(row)
        assert row["source_match"] != "False" and row["sentinel_ok"] != "False"
        if row["acked"] == "True":
            assert row["ram_discarded"] == "True" and row["ram_record"] != "hole"
        groups[row["case"], row["branch"]].append(row)
    for t in read("targets"):
        pages = groups.pop((t["case"], t["branch"]))
        assert len(pages) == int(t["samples"])
        assert [int(p["ordinal"]) for p in pages] == list(range(0, int(t["removed"]), int(t["stride"])))
        assert int(t["sent"]) == int(t["acked"]) + int(t["failed"])
        assert t["held"] == t["lost"] == t["bad_sentinel"] == "0"
        assert t["sentinels"] == t["verified"]
        installed = [p for p in pages if p["installed"] == "True"]
        assert len(installed) == int(t["sampled_installed"])
        assert sum(int(p["ram_target_bytes"] or 0) for p in installed) == int(t["target_bytes"])
        assert sum(not p["ram_target_bytes"] for p in installed) == int(t["ambiguous"])
        if t["arm"] == "fault":
            if t["branch"] == "g0r2":
                assert int(t["timeouts"]) == int(t["sent"]) > 0
            else:
                assert sum(p["sentinel_ok"] == "True" for p in installed) == 1
    assert not groups


def test_block_phases_and_mounted_root():
    records = read("receipts")
    assert len({r["recipe_sha256"] for r in records}) == 1
    assert all(r["cleanup"] == "True" and r["input_digest"] == r["graph_input_digest"] for r in records)
    mounts = {r["case"]: r for r in read("mounts")}
    for r in records:
        assert mounts[r["case"]]["run_id"] == r["run_id"]
        if r["arm"] != "A":
            assert "without journal" in mounts[r["case"]]["line"]
    for r in read("next_blocks"):
        assert int(r["full_pages"]) == int(r["before_pages"]) + int(r["freeze_pages"])
        assert int(r["full_pages"]) == sum(int(r[k]) for k in ("unique_blocks", "repeat_writes", "untracked_pages"))
        assert int(r["sample_pages"]) == sum(int(r["sample_" + k]) for k in ("before", "freeze", "both", "unknown"))
