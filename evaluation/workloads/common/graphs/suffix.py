"""Replay one existing terminal path with its original chain of checkpoints."""
from copy import deepcopy

from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.events import check
from evaluation.workloads.common.sampling.rollout import WIDTHS


def leaves(source):
    """The last fork with only terminal children, in frozen graph order."""
    children = {}
    for wave in source["waves"]:
        for path in wave["paths"]:
            if path["parent"]:
                children.setdefault(path["parent"], []).append(path)
    for group in reversed(list(children.values())):
        if len(group) >= 2 and not any(p["save"] for p in group):
            return [p["id"] for p in group]
    return []


def single(source, name):
    check(source["strategy"] in WIDTHS and source["digests_only"], "expected complete frozen source")
    validate(source)
    paths = {p["id"]: p for w in source["waves"] for p in w["paths"]}
    check(name in leaves(source), "not a terminal of the chosen real fork")
    branch, waves = name, []
    while branch:
        path = deepcopy(paths[branch])
        branch = path["parent"]
        waves.append(dict(paths=[path], release=[branch] if branch else []))
    # Only the private temporary projection contains the source. The public
    # graph has a single owner and the original commands are never edited.
    graph = dict(schema=1, origin=source["origin"], strategy="rollout-single", task=source["task"],
                 input=source["input"], capacity=1, digests_only=True, waves=waves[::-1],
                 source=source, leaf=name)
    graph["digest"] = graph_id(graph)
    return graph


def audit(graph):
    check(graph == single(graph["source"], graph["leaf"]), "changed suffix or checkpoint chain")
