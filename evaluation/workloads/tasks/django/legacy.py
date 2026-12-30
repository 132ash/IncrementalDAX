"""Offline Django BPO from the recorded PATR and TVCache command trees."""
import json

from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import GRAPHS


SOURCES = {
    "patr": "e3205b34efa308cf5011e5faab02d76b1f9103546213537efee74ee248df45c2",
    "tvcache": "36e484bb6d8adf4df96f18c41ee0bdc56d5d380d080bf8205a9aaa5b04716030",
}


def _source(strategy):
    graph = json.loads((GRAPHS / f"django-{strategy}.json").read_bytes())
    check(graph["digest"] == graph_id(graph) == SOURCES[strategy], "changed Django source")
    validate(graph)
    return graph


def _routes(graph):
    """Recover root-to-leaf histories. Cache hits do not add physical commands."""
    histories = {}
    leaves = {}
    for wave in graph["waves"]:
        for path in wave["paths"]:
            parent = path["parent"]
            history = (histories[parent] if parent else []) + path["ops"]
            histories[path["id"]] = history
            if not path["save"]:
                leaves[path["id"]] = (history, path["terminal"])
    return leaves


def derive():
    patr, cache = _source("patr"), _source("tvcache")
    check(patr["input"] == cache["input"], "different Django initial states")
    selection, arrivals = _routes(patr), _routes(cache)
    # Use the first expanded PATR parent. The other expansion belongs to a
    # different patch, so cannot be attached to this trunk's late checkpoint.
    trunk, _ = selection["g2r0"]
    cuts = [1, 2, 7]
    waves = []
    offsets = {}
    start, parent = 0, None
    for turn in cuts:
        end = next(i for i, o in enumerate(trunk) if o["kind"] == "WAIT" and o["turn"] == turn + 1)
        name = f"trunk{turn}"
        stem = dict(id=name, parent=parent, ops=trunk[start:end], save=name)
        waves.append(dict(paths=[stem], release=[]))
        offsets[turn] = end
        start, parent = end, name

    def suffix(source, name, turn):
        history, terminal = source[name]
        end = offsets[turn]
        # A shared action executes only once with its original trunk WAIT.
        # Suffixes retain every recorded wait, score, artifact and verifier.
        def prefix(ops):
            return [op for op in ops[:end] if op["kind"] != "WAIT"]

        check(prefix(history) == prefix(trunk) and history[end]["turn"] == turn + 1,
              "different Django command, outcome or cut")
        return dict(id=name, parent=f"trunk{turn}", save=None, terminal=terminal, ops=history[end:])

    waves.append(dict(paths=[suffix(selection, "g2r0", 7)], release=[]))
    # Interleave both early failed repairs and the late sibling with the
    # original arrival order. All TVCache suffixes include their own failures.
    pending = [suffix(selection, "g1r0", 1), suffix(selection, "g2r1", 7),
               suffix(selection, "g1r1", 1)]
    pending.extend(suffix(arrivals, name, 2) for name in arrivals)
    capacity = cache["capacity"]
    while pending:
        wave, pending = pending[:capacity], pending[capacity:]
        held = {p["parent"] for p in pending}
        release = list(dict.fromkeys(p["parent"] for p in wave if p["parent"] not in held))
        waves.append(dict(paths=wave, release=release))
    graph = dict(schema=1, task="django", strategy="bpo", origin="offline",
                 source_digests=dict(SOURCES), input=patr["input"], digests_only=True,
                 capacity=capacity, cuts=cuts, waves=waves)
    graph["digest"] = graph_id(graph)
    return graph


def audit(graph):
    check(graph == derive(), "changed offline Django BPO cuts, actions or outcomes")
