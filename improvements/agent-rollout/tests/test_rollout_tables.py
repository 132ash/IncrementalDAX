"""Check the published five-graph series and its denominators without VMs."""
from collections import Counter
from importlib import import_module

import pytest

report = import_module("improvements.agent-rollout.scripts.report")
public = import_module("improvements.agent-rollout.scripts.summary")


def test_incomplete_graphs_cannot_be_totalled():
    with pytest.raises(ValueError, match="five complete"):
        list(public.totals([dict(graph=k) for k in list(report.ORDER)[:-1]]))


def test_published_boundaries_and_counts():
    public.summary()
    for arm in "AC":
        waves = [r for r in public.table("waves") if r["arm"] == arm]
        assert len(waves) == 25
        assert sum(int(w["width"]) for w in waves) == 80
        assert sum(int(w["releases"]) for w in waves) == sum(int(w["saves"]) for w in waves) == 23
        for label in report.ORDER:
            expected = report.read(report.GRAPHS / f"{label}.json")["waves"]
            actual = [w for w in waves if w["graph"] == label]
            held = 0
            for graph_wave, w in zip(expected, actual, strict=True):
                assert int(w["width"]) == len(graph_wave["paths"])
                assert int(w["releases"]) == len(graph_wave["release"])
                assert int(w["saves"]) == sum(bool(p["save"]) for p in graph_wave["paths"])
                held += int(w["saves"]) - int(w["releases"])
                assert held == int(w["held"]) >= 0
            assert held == 0
        restores = [r for r in public.table("restores") if r["arm"] == arm]
        assert len(restores) == 72
        assert [(r["graph"], r["branch"]) for r in restores if not r["to_first_ms"]] == [
            ("ruff-patr-long", "g5r0"), ("ruff-patr-long", "g5r1")]
        assert Counter(r["source"] for r in public.table("saves") if r["arm"] == arm) == {
            "initial": 8, "restored": 15}
        assert sum(int(r["TOOL"]) for r in public.table("correctness") if r["arm"] == arm) == 413
