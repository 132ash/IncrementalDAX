"""Import the fixed Xarray 6992 BPO trace. Never sample or rewrite a tool action."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shlex

from .inputs import workload
from .runner.events import check, identity

SOURCE = Path(__file__).resolve().parents[2] / "moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork"
ROLLOUTS = "42a4dc63058f85820cfb04369da48a2a902ef49f738607ee71545fdcb8be4628"
TASK = "cbb5e089798dee077162e4f19266e09f0ccc5d6aecf3299fcd78f2552eb5b7a4"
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
    subset = deepcopy(graph)
    subset.pop("digest", None)
    subset["strategy"] = "bpo-first"
    subset["waves"] = subset["waves"][:2]
    for path in subset["waves"][1]["paths"]:
        path.update(save=None, ops=path["ops"][:1])
    return dict(subset, digest=identity(subset))


def audit(graph):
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
                if op["kind"] == "TOOL":
                    op["command"] = commands[op["action"]]
    return dict(graph, waves=waves)
