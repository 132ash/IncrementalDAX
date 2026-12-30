"""Import Xarray 6992. Derive offline policies from the same recorded actions and outcomes."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shlex

from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.events import check, identity

SOURCE = Path(__file__).resolve().parents[4] / "moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork"
ROLLOUTS = "42a4dc63058f85820cfb04369da48a2a902ef49f738607ee71545fdcb8be4628"
TASK = "cbb5e089798dee077162e4f19266e09f0ccc5d6aecf3299fcd78f2552eb5b7a4"
BPO = "017ea2f0ffa6b51c3a0aaef7281dd92485ba78c600e150e7e5929b5e2543aaee"
DIFF = "git diff --binary | sha256sum"
# Both codes were observed in the original sampling and historical BPO runs.
# Only these non-test probes have a second fully specified feedback digest.
PROBES = {"trace_index_state/001": (0, 1), "trace_index_state/002": (0, 141),
          "early_1_inspect/004": (141, 0)}


def trace():
    raw = (SOURCE / "rollouts.json").read_bytes()
    task = (SOURCE / "task.json").read_bytes()
    check(sha256(raw).hexdigest() == ROLLOUTS and sha256(task).hexdigest() == TASK
          and json.loads(task)["base_commit"] == workload("xarray")["spec"]["base_commit"],
          "different Xarray source")
    paths = json.loads(raw)
    commands, segments, hashes = {}, {}, {}
    for name in dict.fromkeys(s for path in paths.values() for s in path):
        data = (SOURCE / "segments" / name / "actions.tsv").read_bytes()
        hashes[name] = sha256(data).hexdigest()
        header, *rows = data.decode().splitlines()
        check(header == "step\tsha256\tcommand" and len(rows) >= 2, "action table")
        segments[name] = []
        for n, row in enumerate(rows, 1):
            step, digest, cmd = row.split("\t")
            check(step == f"{n:03}" and digest == sha256(cmd.encode()).hexdigest(), "action digest")
            key = name + "/" + step
            segments[name].append(key)
            commands[key] = ("cd /testbed && timeout --signal=TERM --kill-after=10s 300s "
                             "bash -o pipefail -c " + shlex.quote(cmd))
    check(len(segments) == 17 and len(commands) == 104, "Xarray action count")
    return paths, segments, commands, hashes


def skeleton():
    paths, segments, _, hashes = trace()
    trunk = paths["backbone"]

    def branch(name, parent, names, save=False):
        ops = [dict(kind="TOOL", action=action, timeout=320) for s in names for action in segments[s]]
        if not save:
            ops.append(dict(kind="ARTIFACT", command=DIFF, timeout=320))
        return dict(id=name, parent=parent, save=name if save else None, ops=ops)

    def side(group, parent, offset):
        return [branch(k, parent, paths[k][offset:]) for k in paths if k.startswith(group)]

    waves = [
        dict(paths=[branch("S1", None, trunk[:2], True)], release=[]),
        dict(paths=[branch("S2", "S1", trunk[2:4], True), *side("early", "S1", 2)], release=["S1"]),
        dict(paths=[branch("backbone", "S2", trunk[4:]), *side("late", "S2", 4)], release=["S2"]),
    ]
    return dict(schema=1, task="xarray", strategy="bpo", capacity=4, input=workload("xarray"),
                digests_only=True, rollouts=ROLLOUTS, segments=hashes, waves=waves)


def first_wave(graph):
    """Restrict only the dedicated restore diagnostic. Retire all four siblings together."""
    check(graph["strategy"] == "bpo", "first-wave probes require Xarray BPO")
    subset = deepcopy(graph)
    subset.pop("digest", None)
    subset["strategy"] = "bpo-first"
    subset["waves"] = subset["waves"][:2]
    for path in subset["waves"][1]["paths"]:
        path.update(save=None, ops=path["ops"][:1])
    return dict(subset, digest=identity(subset))


def _cache(graph, paths):
    """Index the two shared prefixes of the seven recorded routes, then admit three batches."""
    routes, segments, _, _ = trace()
    owner = paths["S1"], paths["S2"]
    entries = []
    state = graph["input"]["input_digest"]
    for p in owner:
        # The key commits to the exact commands (via the locked TSV references)
        # and accepted feedback, including the two ambiguous prefix probes.
        key = identity([state, p["ops"]])
        p["cache_key"] = key
        entries.append(dict(state=state, hit=key, ns=0,
                            commands=[[None, op["action"]] for op in p["ops"]]))
        state = key
    batches = [("backbone", "early_1", "late_1"), ("early_2", "late_2"), ("early_3", "late_3")]
    graph.update(cache=dict(slots=2, policy="longest recorded prefix"),
                 batches=list(map(len, batches)),
                 waves=[dict(paths=[p], release=[]) for p in owner])
    for i, batch in enumerate(batches):
        for name in batch:
            path = paths[name]
            remaining = [k for s in routes[name] for k in segments[s]]
            hits = []
            ancestor = None
            for p, entry in zip(owner, entries):
                prefix = [key for _, key in entry["commands"]]
                if remaining[:len(prefix)] != prefix:
                    break
                hits.append(entry)
                ancestor = p["id"]
                remaining = remaining[len(prefix):]
            check(ancestor == path["parent"] and
                  remaining == [o["action"] for o in path["ops"] if "action" in o],
                  "Xarray cache hit does not reconstruct the recorded route")
            # The first arrival built the prefix. Only later routes hit it.
            path["cached_turns"] = [] if name == "backbone" else hits
        release = ["S1", "S2"] if i == len(batches) - 1 else []
        graph["waves"].append(dict(batch=i, paths=[paths[n] for n in batch], release=release))


def _selection(graph, paths):
    """Score existing focused pytest calls in place. No inserted tests or invented feedback."""
    graph["selection"] = dict(keep=[1, 2], minimum=1, expand=[4, 1], tie="path index")
    first, second = graph["waves"][1:]
    parents = first["paths"]
    children = second["paths"]
    fields = [
        ["core_patch/005", "early_1_finish/005", "early_2_finish/005", "early_3_finish/007"],
        ["backbone_finish/005", "late_1_finish/005", "late_2_finish/005", "late_3_finish/004"],
    ]
    for generation, frontier in enumerate((parents, children)):
        passed = []
        for path, key in zip(frontier, fields[generation], strict=True):
            op, = [o for o in path["ops"] if o.get("action") == key]
            op["kind"] = "SCORE"
            path["score"] = [int(op["status"] == 0)]
            if path["score"][0]:
                passed.append(path)
        selected = passed[:graph["selection"]["keep"][generation]]
        for path in frontier:
            path["decision"] = ("expand" if generation == 0 else "continue") if path in selected else "prune"
        if generation == 0:
            # The source contains further exploration only for the main patch.
            check(selected == [paths["S2"]] and all(c["parent"] == "S2" for c in children),
                  "selected Xarray parent has no recorded continuations")
    final = []
    for path in selected:
        # Resume each passing patch for its remaining checks and original diff.
        ops = path["ops"]
        cut = next(i + 1 for i, o in enumerate(ops) if o["kind"] == "SCORE")
        path.update(save=path["id"], ops=ops[:cut])
        final.append(dict(id=path["id"] + "_final", parent=path["id"], save=None, ops=ops[cut:]))
    graph["waves"].append(dict(paths=final, release=[p["id"] for p in selected]))


def derive(strategy):
    """Reconstruct an imported graph from the immutable BPO reference, including all digests."""
    from evaluation.workloads.runner.policy import GRAPHS

    graph = json.loads((GRAPHS / "xarray-bpo.json").read_bytes())
    check(graph["strategy"] == "bpo" and graph["digest"] == BPO, "unknown Xarray reference")
    audit(graph)
    graph.pop("digest")
    check(identity(graph) == BPO, "changed Xarray reference")
    graph.update(strategy=strategy, source_digest=BPO)
    paths = {p["id"]: p for wave in graph["waves"] for p in wave["paths"]}
    {"tvcache": _cache, "patr": _selection}[strategy](graph, paths)
    graph["digest"] = identity(graph)
    return graph


def audit(graph):
    if graph["strategy"] in ("tvcache", "patr"):
        check(graph == derive(graph["strategy"]), "changed Xarray policy, route or feedback")
        return
    expected = skeleton()
    if graph["strategy"] == "bpo-first":
        expected = first_wave(expected)
        del expected["digest"]
    stripped = deepcopy(graph)
    del stripped["digest"]
    for wave in stripped["waves"]:
        for path in wave["paths"]:
            for op in path["ops"]:
                status = op.pop("status")
                if op.get("action") in PROBES:
                    alt = op.pop("alternate", {})
                    check((status, alt.get("status")) == PROBES[op["action"]]
                          and set(alt) == {"expected", "status"} and len(alt["expected"]) == 64
                          and alt["expected"] != op["expected"], "Xarray probe outcomes")
                check(status in ((0,) if op["kind"] == "ARTIFACT" else (0, 1, 127, 141)),
                      "unexpected Xarray exit")
                op.pop("expected")
    check(stripped == expected, "Xarray topology, input or action order changed")


def matched(graph, events):
    """Select pre-frozen pairs by event index, retaining the actual status for strict audit."""
    waves = deepcopy(graph["waves"])
    paths = {p["id"]: p for w in waves for p in w["paths"]}
    for e in events:
        if e["kind"] == "TOOL":
            op = paths[e["branch_id"]]["ops"][e["index"]]
            if "alternate" in op and e["exit_code"] == op["alternate"]["status"]:
                op.update(op["alternate"])
    return dict(graph, waves=waves)


def expand(graph):
    """Resolve TSV references before replay, leaving the frozen graph digest intact."""
    commands = trace()[2]
    waves = deepcopy(graph["waves"])
    for wave in waves:
        for path in wave["paths"]:
            for op in path["ops"]:
                if "action" in op:
                    op["command"] = commands[op["action"]]
    return dict(graph, waves=waves)
