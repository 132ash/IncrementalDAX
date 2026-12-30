"""The offline policy transforms may change scheduling, never observed command histories."""
import asyncio
from types import SimpleNamespace

import pytest

from evaluation.workloads.runner.engine import Engine, graph_id, validate
from evaluation.workloads.runner.events import canonical
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.tasks.xarray.legacy import derive, expand


def histories(graph):
    live, terminal = {}, {}
    for wave in expand(graph)["waves"]:
        for path in wave["paths"]:
            history = live.get(path["parent"], ()) + tuple(
                (op["command"], op["status"], op["expected"]) for op in path["ops"]
            )
            if path["save"]:
                live[path["id"]] = history
            else:
                terminal[path["id"].removesuffix("_final")] = history
        for name in wave["release"]:
            live.pop(name)
    assert not live and len(terminal) == 7
    return terminal


@pytest.mark.parametrize("strategy", ["tvcache", "patr"])
def test_offline_xarray_preserves_seven_paths_and_rejects_new_decisions(strategy):
    target = GRAPHS / f"xarray-{strategy}.json"
    graph = read_graph(target)
    assert canonical(derive(strategy)) + b"\n" == target.read_bytes()
    assert histories(graph) == histories(read_graph(GRAPHS / "xarray-bpo.json"))
    m = quality(graph)
    if strategy == "tvcache":
        assert (m["calls"], m["cache_hits"], m["across_batches"]) == (104, 9, 6)
        graph["waves"][-1]["paths"][0]["cached_turns"].clear()
    else:
        assert (m["calls"], m["scores"], m["pruned"], m["depth"]) == (96, 8, 5, 3)
        graph["waves"][1]["paths"][0]["score"][0] = 0
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match="Xarray policy"):
        validate(graph)


def test_pruned_diffs_follow_scoring_barrier_and_keep_original_test_commands():
    graph = read_graph(GRAPHS / "xarray-patr.json")
    observed = {}

    class Branch:
        def __init__(self, name):
            self.name = name
            observed[name] = []

        async def operation(self, op):
            assert op["command"]
            if op["kind"] == "SCORE":
                assert " -m pytest " in op["command"]
            observed[self.name].append(op)

    async def wave(jobs):
        paths = []
        for name, _, job in jobs:
            path = Branch(name)
            await job(path)
            paths.append(path)
        return paths

    def frontier(_, wave):
        for p in wave["paths"]:
            if p.get("decision") == "prune":
                kinds = [op["kind"] for op in observed[p["id"]]]
                assert "SCORE" in kinds and "ARTIFACT" not in kinds

    async def close_wave(paths, saves, release):
        for p in paths:
            if p.name not in saves:
                assert observed[p.name][-1]["kind"] == "ARTIFACT"

    driver = SimpleNamespace(graph=graph, wait="zero", wave=wave, close_wave=close_wave,
                             probe=SimpleNamespace(frontier=frontier))
    asyncio.run(Engine.playback(driver))
    assert observed == {p["id"]: p["ops"] for w in expand(graph)["waves"] for p in w["paths"]}
