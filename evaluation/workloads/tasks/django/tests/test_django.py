"""The offline BPO changes scheduling, not the recorded repairs or their verdicts."""
import pytest

from evaluation.workloads.tasks.django.legacy import derive
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.events import canonical
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph


def test_bpo_preserves_django_histories_and_all_failures():
    def histories(graph):
        routes, terminal, waits = {None: []}, {}, {}
        for wave in graph["waves"]:
            for p in wave["paths"]:
                ops = p["ops"]
                routes[p["id"]] = routes[p["parent"]] + [o for o in ops if o["kind"] != "WAIT"]
                if not p["save"]:
                    terminal[p["id"]] = (p["terminal"], routes[p["id"]])
                for op in ops:
                    if op["kind"] == "WAIT":
                        assert op["request_id"] not in waits
                        waits[op["request_id"]] = op["ns"]
        return terminal, waits

    files = {s: GRAPHS / f"django-{s}.json" for s in ("bpo", "patr", "tvcache")}
    graph = read_graph(files["bpo"])
    assert canonical(derive()) + b"\n" == files["bpo"].read_bytes()
    stats = quality(graph)
    assert (stats["frontier"], stats["saves"], stats["forks"]) == ("1 1 1 1 8 8 7", 3, 26)
    assert (stats["calls"], stats["scores"], stats["cache_hits"]) == (157, 18, 0)
    paths, waits = histories(graph)
    patr, early = histories(read_graph(files["patr"]))
    tvcache, late = histories(read_graph(files["tvcache"]))
    assert paths == {**tvcache, **{k: v for k, v in patr.items() if k not in ("g3r0", "g3r1")}}
    assert len(paths) == 24 and sum(ops[-1]["status"] for _, ops in paths.values()) == 4
    assert len(waits) == 173 and waits.items() <= (early | late).items()


@pytest.mark.parametrize("change", ["cut", "time", "outcome"])
def test_bpo_rejects_rehashed_django_changes(change):
    graph = derive()
    if change == "cut":
        graph["waves"][4]["paths"][0]["parent"] = "trunk2"
    elif change == "time":
        graph["waves"][0]["paths"][0]["ops"][0]["ns"] += 1
    else:
        graph["waves"][4]["paths"][0]["ops"][-1]["status"] = 0
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match="offline Django BPO"):
        validate(graph)
