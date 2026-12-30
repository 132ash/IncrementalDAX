"""The controlled schedule must preserve actual Ruff programs and recorded requests."""
import json

import pytest

from evaluation.workloads.tasks.ruff.legacy import derive
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.events import canonical
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import GRAPHS


def test_ruff_cache_preserves_four_terminal_histories_and_waits():
    original = json.loads((GRAPHS / "ruff-bpo.json").read_bytes())
    graph = derive()
    assert canonical(graph) + b"\n" == (GRAPHS / "ruff-tvcache.json").read_bytes()
    info = quality(graph)
    assert (info["frontier"], info["cache_hits"], info["across_batches"]) == ("1 1 2 2", 6, 4)
    assert (info["scores"], info["saves"], info["forks"], info["evicted"]) == (3, 2, 5, 1)

    def histories(g, selected):
        routes, waits = {None: []}, []
        for wave in g["waves"]:
            for p in wave["paths"]:
                if p["id"] not in selected:
                    continue
                routes[p["id"]] = routes[p["parent"]] + [op for op in p["ops"] if op["kind"] != "WAIT"]
                for op in p["ops"] + p.get("cached_turns", []):
                    if "request_id" in op:
                        waits.append((op["request_id"], op["ns"]))
        return {p: routes[p] for p in selected if "-s" in p}, sorted(waits)

    selected = {"trunk1", "trunk2", "trunk2-s0", "trunk1-s0", "trunk1-s1", "trunk1-s2"}
    assert histories(graph, selected) == histories(original, selected)


@pytest.mark.parametrize("field", ["ns", "hit", "state"])
def test_ruff_cache_rejects_rehashed_false_hits(field):
    graph = derive()
    event = graph["waves"][-1]["paths"][0]["cached_turns"][1]
    event[field] = 0 if field == "ns" else "0" * 64
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match="Ruff TVCache"):
        validate(graph)
