"""Reject a changed policy or source even if a graph is rehashed."""

import pytest

from evaluation.archive.workloads import derive
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph


@pytest.mark.parametrize("strategy,change,error", [
    ("bpo", "cut", "wrong controlled path"),
    ("bpo", "command", "changed task action"),
    ("bpo", "stdin", "unexpected controlled action status"),
    ("bpo", "release", "wrong controlled releases"),
    ("patr", "winner", "changed selection"),
    ("patr", "lower_rank", "score mismatch"),
    ("tvcache", "hit", "false cache hit"),
    ("tvcache", "eviction", "observed cost policy changed"),
])
def test_rehash_does_not_authorize_changed_policy(strategy, change, error):
    graph = read_graph(GRAPHS / f"sqlite-{strategy}.json")
    waves = graph["waves"]
    if change == "cut":
        waves[-1]["paths"][0]["parent"] = "cut1"
    elif change == "command":
        waves[0]["paths"][0]["ops"][0]["command"] += " && true"
    elif change == "stdin":
        waves[0]["paths"][0]["ops"][0]["stdin"] = "unexpected input"
    elif change == "release":
        waves[-1]["release"].reverse()
    elif change == "winner":
        waves[1]["paths"][1]["rank"] += 1
    elif change == "lower_rank":
        waves[1]["paths"][2]["rank"] -= 1
    elif change == "hit":
        waves[-1]["paths"][0]["cached_turns"][1]["hit"] = "0" * 64
    else:
        waves[1]["paths"][0]["evicted"] = "cut1"
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match=error):
        validate(graph)


NAMES = ("django-bpo", "ruff-tvcache", "xarray-patr", "xarray-tvcache")


def test_drift_is_rejected_before_writing_the_first_graph(tmp_path, monkeypatch):
    for name in NAMES:
        file = f"{name}.json"
        data = (GRAPHS / file).read_bytes()
        (tmp_path / file).write_bytes(data if name != NAMES[-1] else data.rstrip())
    monkeypatch.setattr(derive, "GRAPHS", tmp_path)
    with pytest.raises(ValueError, match="changed frozen graph xarray-tvcache"):
        derive.export(tmp_path / "out")
    assert not (tmp_path / "out").exists()
