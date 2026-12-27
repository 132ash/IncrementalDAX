"""Check the published denominators, units and summaries without the private VM data."""
import csv
from math import prod
from pathlib import Path

import pytest

from improvements.readiness.scripts.view import METRICS, load

RESULTS = Path(__file__).resolve().parents[1] / "results"


def read(name):
    with (RESULTS / (name + ".csv")).open(newline="") as source:
        return list(csv.DictReader(source))


def test_public_arms_and_rounded_ratios():
    assert len(load(RESULTS)) == 18
    runs, checks = read("runs"), read("rechecks")
    assert len(runs) == 72
    selected = {r["graph"] for r in read("flagged")}
    assert {r["graph"] for r in checks} == selected and len(checks) == 8 * len(selected)
    for graph in selected:
        for arm in "SI":
            positions = [int(r["position"]) for r in checks if r["graph"] == graph and r["arm"] == arm]
            assert sorted(positions) == [1, 2, 3, 4]
    assert len({r["result_sha256"] for r in runs + checks}) == len(runs) + len(checks)
    for row in runs + checks:
        assert int(row["calls"]) == 12
        assert float(row["tool_mean_ms"]) * 12 == pytest.approx(
            float(row["child_ms"]) * 8 + float(row["prefix_tool_s"]) * 1000, abs=.00052)
        assert float(row["avg_gib"]) * float(row["seconds"]) == pytest.approx(
            float(row["gib_s"]), abs=.00002)
        assert float(row["monitor_gib_s"]) >= float(row["gib_s"])
        for key in ("tool", "child", "first"):
            assert 0 < float(row[key + "_p50_ms"]) <= float(row[key + "_p95_ms"])


def test_whole_matrix_and_subgroups_are_equally_weighted_without_rechecks():
    raw = read("pairs")
    for row in read("aggregate"):
        subset = [r for r in raw if row["round"] in ("both", r["round"])
                  and row["group"] in ("all", *r["graph"].split("-", 1))]
        assert len(subset) == int(row["pairs"]) > 0
        for metric in METRICS:
            key = metric + "_pct"
            ratios = [1 + float(r[key])/100 for r in subset]
            assert float(row[key]) == pytest.approx(100 * (prod(ratios)**(1/len(ratios)) - 1), abs=2e-6)
            assert int(row[metric + "_lower"]) == sum(x < 1 for x in ratios)
