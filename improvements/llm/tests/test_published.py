"""Verify the public link from model decisions to the paired execution costs."""
import csv
import json
from math import fsum
from pathlib import Path
from statistics import geometric_mean

import pytest

from evaluation.workloads.model_client import LIMITS
from evaluation.workloads.runner.policy import AGENT_CAPS, EXPLORE_TASKS, graph_path
from improvements.llm.scripts.matrix import CONTROLS, schedule
from improvements.readiness.scripts.view import METRICS, load

RESULTS = Path(__file__).resolve().parents[1] / "results"


def read(name):
    with (RESULTS / (name + ".csv")).open(newline="") as stream:
        return list(csv.DictReader(stream))


def test_all_model_decisions_and_costs_match_the_frozen_graphs():
    samples, decisions = read("sampling"), read("decisions")
    assert len(samples) == len(AGENT_CAPS) == 24
    assert {r["graph"] for r in samples} == set(AGENT_CAPS)
    assert len({r["provider_request_sha256"] for r in decisions}) == len(decisions) == 288
    for sample in samples:
        name = sample["graph"]
        graph = json.loads(graph_path(name).read_bytes())
        assert graph["digest"] == sample["digest"]
        paths = {p["id"]: p for w in graph["waves"] for p in w["paths"]}
        rows = [d for d in decisions if d["graph"] == name]
        assert len(rows) == len(paths) == 12
        assert set(paths) == {r["branch"] for r in rows}
        for row in rows:
            path = paths[row["branch"]]
            assert path["arguments"] == json.loads(row["arguments"])
            assert all(str(v) == row[k] for k, v in path["inference"].items())
            tool, = (op for op in path["ops"] if op["kind"] == "TOOL")
            assert tool["expected"] == row["observation_sha256"]
        assert int(sample["sibling_different"]) + int(sample["sibling_same"]) == 4
        assert sum(int(d["same_as_sibling"] or 0) for d in rows) == 2 * int(sample["sibling_same"])
        usage = fsum(float(d["cost_usd"]) for d in rows)
        assert usage <= float(sample["usage_usd"]) + 1e-12
        budget = sum(float(sample[k]) for k in ("prior_usd", "held_usd", "usage_usd"))
        assert budget == pytest.approx(graph["estimated_usd"]) and budget <= LIMITS["max_cost_usd"]


def test_published_execution_order_and_denominators():
    assert len(load(RESULTS, agent=True)) == 24
    samples = {r["graph"]: r for r in read("sampling")}
    runs = read("runs")
    assert len({r["result_sha256"] for r in runs}) == len(runs) == 96
    assert len({r["build"] for r in runs}) == 1
    for rnd in ("r1", "r2"):
        part = [r for r in runs if r["round"] == rnd]
        assert [(r["graph"], r["arm"]) for r in part] == [
            (g, "I" if arm == "C" else "S") for g, arm in schedule(rnd)]
    for r in runs:
        sample = samples[r["graph"]]
        assert sample["digest"] == r["digest"]
        assert r["calls"] == sample["decisions"] and r["saves"] == sample["saves"]
        assert r["ends"] == r["passed"] == sample["verifications"]
        assert float(r["avg_gib"]) * float(r["seconds"]) == pytest.approx(float(r["gib_s"]), abs=.00002)
    pairs = read("pairs")
    groups = {"six": EXPLORE_TASKS, "controls": CONTROLS}
    totals = read("aggregate")
    assert {(r["group"], r["round"]) for r in totals if r["group"] in groups} == {
        (group, rnd) for group in groups for rnd in ("r1", "r2", "both")}
    for row in totals:
        label = row["group"]
        part = [p for p in pairs if row["round"] in ("both", p["round"]) and (
            label in ("all", *p["graph"].split("-", 1))
            or p["graph"].split("-", 1)[0] in groups.get(label, ()))]
        assert len(part) == int(row["pairs"]) > 0
        for k in METRICS:
            field = k + "_pct"
            ratio = geometric_mean(1 + float(p[field])/100 for p in part)
            assert float(row[field]) == pytest.approx(100 * (ratio - 1), abs=2e-6)
