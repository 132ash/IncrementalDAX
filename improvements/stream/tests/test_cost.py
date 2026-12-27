"""Check that backend improvements cannot be inferred from a slower S alone."""
import csv
from math import isclose
from pathlib import Path
from statistics import geometric_mean

from evaluation.workloads.runner.policy import graph_path
from improvements.stream.scripts.matrix import BUILDS, GRAPHS, ROUNDS, SWEEPS, read, schedule
from improvements.stream.scripts.recheck import GRAPH, ORDERS

RESULTS = Path(__file__).resolve().parents[1] / "results"


def rows(name):
    with (RESULTS / (name + ".csv")).open(newline="") as stream:
        return list(csv.DictReader(stream))


def test_paired_work_load_and_order():
    runs = rows("runs")
    assert len(runs) == len({r["result_sha256"] for r in runs}) == 48
    builds = {}
    for version, rnd in SWEEPS:
        part = [r for r in runs if r["variant"] == version and r["round"] == rnd]
        assert [(r["graph"], r["arm"]) for r in part] == [
            (g, "I" if a == "C" else a) for g, a in schedule(rnd)]
        assert sorted(int(r["position"]) for r in part) == list(range(1, 9))
        for r in part:
            assert builds.setdefault(version, r["build"]) == r["build"]
            assert r["digest"] == read(graph_path(r["graph"]))["digest"]
            checks = "5" if r["graph"].endswith("patr") else "8"
            assert (r["calls"], r["ends"], r["passed"], r["cap_hits"]) == ("12", checks, checks, "0")
    assert len(set(builds.values())) == 3
    for g in GRAPHS:
        assert [a for h, a in schedule("r1") if h == g] == [a for h, a in schedule("r2") if h == g][::-1]


def test_comparison_uses_each_arm_and_round_once():
    runs = rows("runs")
    summary = rows("comparison")
    assert len(summary) == 25
    for row in summary:
        total = sum(float(row[k + "_delta_ms"]) for k in ("children", "cut0", "cut1", "cut2", "cut3"))
        assert isclose(float(row["tools_delta_ms"]), total, abs_tol=.01)
    for version in BUILDS:
        for task in ("sqlite", "hf"):
            group = "sqlite-patr" if task == "sqlite" else "hf-all"
            row, = (r for r in summary if r["variant"] == version and r["group"] == group)
            for metric in ("tool_mean_ms", "child_ms", "seconds", "peak_gib"):
                means = {}
                for arm in "SI":
                    part = [r for r in runs if r["variant"] == version and r["arm"] == arm
                            and r["graph"].startswith(task + "-")]
                    assert len(part) == int(row["pairs"]) and {r["round"] for r in part} == set(ROUNDS)
                    means[arm] = geometric_mean(float(r[metric]) for r in part)
                    assert isclose(float(row[arm + "_" + metric]), means[arm], abs_tol=2e-6)
                assert isclose(float(row[metric + "_pct"]), (means["I"]/means["S"]-1)*100, abs_tol=1e-4)


def test_rechecks_have_the_same_graph_and_build_but_independent_results():
    runs = rows("runs")
    expected = {(r["graph"], r["digest"], r["build"]) for r in runs
                if r["variant"] == "new" and r["graph"] == GRAPH}
    for table in ("recheck", "replica"):
        checks = rows(table)
        assert [(r["round"], int(r["position"]), r["arm"]) for r in checks] == [
            (name, pos, "I" if arm == "C" else "S") for name, order in ORDERS.items()
            for pos, (_, arm) in enumerate(order, 1)]
        assert {(r["graph"], r["digest"], r["build"]) for r in checks} == expected
        runs.extend(checks)
    assert len({r["result_sha256"] for r in runs}) == 64
    diagnostic = rows("diagnostic")
    assert len({r["result_sha256"] for r in runs + diagnostic}) == 66
    for r in diagnostic:
        assert 0 <= int(r["slow_128k"]) <= int(r["slow"]) <= int(r["issued"])
        assert 0 <= float(r["slow_union_s"]) <= float(r["read_union_s"]) <= float(r["seconds"])
