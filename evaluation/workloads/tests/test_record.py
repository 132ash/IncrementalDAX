"""Controlled workflows have no model requests and retain unsuccessful candidates."""
import asyncio
from types import SimpleNamespace

import pytest

from evaluation.workloads.record import collect
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph


@pytest.mark.parametrize("task", ["sqlite", "c4", "hf"])
def test_controlled_graphs_share_setup_and_preserve_the_entire_frontier(task):
    bpo, cache, patr = [read_graph(GRAPHS / f"{task}-{s}.json") for s in ("bpo", "tvcache", "patr")]
    assert len({g["waves"][0]["paths"][0]["ops"][0]["command"] for g in (bpo, cache, patr)}) == 1
    for graph in (bpo, cache, patr):
        m = quality(graph)
        assert (m["model_turns"], m["wait_sum_s"], m["saves"]) == (0, 0, 2)
        assert all("feedback" not in op for w in graph["waves"] for p in w["paths"] for op in p["ops"])

    branches = bpo["waves"][-1]["paths"]
    assert [p["parent"] for p in branches] == ["cut0", "cut1", "cut0", "cut1"]
    arrivals = [p for w in cache["waves"][2:] for p in w["paths"]]
    m = quality(cache)
    assert (m["frontier"], m["cache_hits"], m["across_batches"], m["evicted"]) == ("1 1 2 2", 6, 4, 1)
    candidates = patr["waves"][1]["paths"]
    winner = max(candidates, key=lambda p: p["rank"])
    assert [p["parent"] for p in patr["waves"][2]["paths"]] == [winner["id"]] * 2
    assert quality(patr)["pruned"] == 3
    for group in zip(branches, arrivals, candidates, strict=True):
        assert len({p["ops"][0]["command"] for p in group}) == 1
    if task == "sqlite":
        # A tie keeps the first repair. The wrong scalar and date-free updates
        # must still reach the independent oracle, even after pruning.
        assert [p["rank"] for p in candidates] == [3, 3, 2, 2]
        assert winner["id"] == "p0"
        for paths in (branches, arrivals, candidates):
            assert [p["ops"][-1]["status"] for p in paths[2:]] == [1, 1]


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


@pytest.mark.parametrize("status,stderr", [(1, ""), (0, "failed to load input")])
def test_record_does_not_publish_a_failed_ingestion(status, stderr):
    async def failed(command, kind):
        return {"exit_code": status, "stderr": stderr}

    async def wave(jobs):
        (name, _, run), = jobs
        await run(SimpleNamespace(name=name, exec=failed))

    driver = SimpleNamespace(graph=dict(task="sqlite", strategy="bpo"), wave=wave)
    with pytest.raises(ValueError, match="cut0: TOOL failed"):
        asyncio.run(collect(driver))
