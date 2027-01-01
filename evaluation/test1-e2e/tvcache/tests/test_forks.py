"""Check the selected TVCache splits using the public commands and measured I/O."""
from collections import Counter
from itertools import combinations

from evaluation.workloads.common.graphs import corpus
from evaluation.workloads.common.replay import asi_summary


def test_forks():
    for name in corpus.FOLLOWUPS:
        meta = corpus.verify(name, strategy="tvcache")
        rows = asi_summary.observations(asi_summary.E2E.parent / "tvcache" / name)
        assert all((r["saves"], r["first_count"], r["ends"]) == ("3", "6", "4") for r in rows)
        traces = {f"t{i}": [] for i in range(4)}
        nodes = {p["id"]: p["traces"] for w in meta["waves"] for p in w["paths"]}
        for op in corpus.trajectory(name, strategy="tvcache"):
            if op["kind"] == "TOOL":
                assert set(op["verification_sectors"]) == set(nodes[op["branch"]])
                for trace in nodes[op["branch"]]:
                    traces[trace].append(op["command"])
        early, middle, deep = meta["cuts"]
        lengths = [len(x) for x in traces.values()]
        assert 0 < early < middle < deep
        assert 3 * early <= min(lengths[0], max(lengths[1:])) and 2 * deep >= max(lengths[2:])
        ends = Counter(next(i for i, (x, y) in enumerate(zip(a, b)) if x != y)
                       for a, b in combinations(traces.values(), 2))
        assert ends == {early: 3, middle: 2, deep: 1}


def test_xarray_pipeline_is_bound_to_the_exact_cell(tmp_path):
    from evaluation.workloads.runner.events import canonical
    from evaluation.workloads.tasks.xarray import pipeline
    from evaluation.workloads.common.replay.pipeline import registered

    label = "xarrayclean-rollout-tvcache"
    folder = tmp_path / (label + "-r1-I") / "replay" / label / "C"
    graph = dict(digest=pipeline.TV, strategy="rollout-tvcache")
    record = dict(task="xarrayclean", graphs={label: pipeline.TV}, bpo=pipeline.REVISED, inspection=pipeline.TV_POLICY)
    lock = tmp_path / "asi.json"
    lock.write_bytes(canonical(record) + b"\n")
    assert registered(folder, graph)
    assert not registered(folder.with_name("S"), graph)
    for invalid in (dict(inspection=pipeline.POLICY), dict(bpo=pipeline.GRAPH), dict(graphs={label: "other"})):
        lock.write_bytes(canonical(dict(record, **invalid)) + b"\n")
        assert not registered(folder, graph)
