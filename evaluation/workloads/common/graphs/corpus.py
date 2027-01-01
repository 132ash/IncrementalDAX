"""Current three-graph corpus. No staging directory, credential or private capture is published."""
import argparse
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from evaluation.workloads.common.contracts import private_input
from evaluation.workloads.common.sampling.design import evidence
from evaluation.workloads.common.replay import bpo
from evaluation.workloads.runner.events import check

WORKLOADS = Path(__file__).resolve().parents[2]
# Sampling, audited S/I comparison and 32 GiB upstream receipt. An imported
# pair's actual execution directory is separately checked by asi.prior().
SOURCES = {
    "maven":    ("uTtVJsDu", "0OjCRtZS", "RMe2jvUV"),
    "fasttext": ("7D880m0m", "r8kzltdu", "YWAe0bwp"),
    "c4":       ("40N9xYUg", "meTOZ1VK", "JfZxEGsr"),
    "cython":   ("fVJUAI6m", "w3WAaSLc", "Qary7D1J"),
    "xarray":   ("gtaDFicw", "59r5DeQP", "LEq2ltoY"),
    "pdf":      ("TtCTxBmT", "hh8f4hNT", "RXmhNx5T"),
}


# Private executions are grouped by task under a single campaign directory.
FOLLOWUPS = dict.fromkeys(SOURCES, "eGmwfY4D")


def execution(name):
    return Path("/data") / ("idax-graphs-" + FOLLOWUPS[name]) / name


def task(name):
    check(name in SOURCES, "unknown BPO task")
    return "xarrayclean" if name == "xarray" else name


def origins(name):
    label = task(name)
    _, pair, agent = SOURCES[name]
    return Path(f"/data/idax-{label}-asi-{pair}"), Path(f"/data/idax-{label}-agentenv32-{agent}")


def sampled_io(name, strategy="bpo"):
    """Only the VM device deltas are needed from the sampling host."""
    scope = "three" if name == "c4" else "derived"
    base = Path(f"/data/idax-{task(name)}-{scope}-{SOURCES[name][0]}")
    if strategy != "bpo" and name != "c4":
        base = execution(name)
    folder = base / "upstream/sample" / (task(name) + "-rollout-" + strategy)
    events = json.loads((folder / "result.json").read_bytes())["events"]
    paths = {}
    for event in events:
        if event["kind"] == "TOOL":
            delta, = evidence([event])
            paths.setdefault(delta["branch"], []).append((event["feedback_id"], delta))
    return paths


def verification_feedback(name, graph, op, sample, feedback, captures):
    """When a display reader was needed, bind the device delta to that same raw response."""
    from evaluation.workloads.common.replay import replay
    from evaluation.workloads.runner.engine import observable

    if feedback == op["expected"] or "replay_expected" in op:
        return True
    reader = replay.operation_reader(graph, op)
    if not reader:
        return False
    if not captures:
        folder = execution(name) / "upstream/sample" / (task(name) + "-rollout-tvcache")
        with (folder / "feedback.jsonl").open() as stream:
            for r in map(json.loads, stream):
                check(r["event"] not in captures, "duplicate TVCache feedback")
                captures[r["event"]] = r
    row = captures[sample["event"]]
    raw, _, reason = replay.compare_operation(graph, op, observable(row["actual"], verbatim=True), reader=reader)
    return (row["branch"] == sample["branch"] and row["command"] == op["command"]
            and raw == feedback and reason is None)


def describe(name, graph):
    """The discovery commands equal the concatenated trunk. Store each command once."""
    strategy = graph["strategy"].removeprefix("rollout-")
    events = sampled_io(name, strategy)
    edit = graph.get("tool_edit", {})
    steps, waves = [], []
    natural = iter(graph.get("natural", {}).get("ops", []))
    shared = strategy == "tvcache"
    offsets = dict.fromkeys(events, 0)
    captures = {}
    for wave_id, wave in enumerate(graph["waves"], 1):
        paths = []
        for branch in wave["paths"]:
            key, ops = branch["id"], branch["ops"]
            tools = sum(op["kind"] == "TOOL" for op in ops)
            traces = branch.get("traces", [key])
            terminal = traces[0] if not branch["save"] else None
            item = dict(id=key, parent=branch["parent"], save=branch["save"], tools=tools,
                        passed=graph["scores"].get(terminal, {}).get("passed"))
            if shared:
                item["traces"] = traces
            if strategy != "bpo" and terminal:
                item["ending"] = graph["endings"][terminal]
            paths.append(item)
            if not shared:
                samples = events.pop(key, [])
                check(len(samples) == tools, "wrong sampling path")
            for n, op in enumerate(ops, 1):
                if key.startswith("trunk"):
                    before = next(natural)
                    check(all(op[k] == before[k] for k in ("kind", "command", "stdin", "status", "timeout")),
                          "discovery and trunk differ")
                row = dict(wave=wave_id, branch=key, step=n, kind=op["kind"], status=op["status"],
                           timeout=op["timeout"], command=op["command"])
                if op["stdin"]:
                    row["stdin"] = op["stdin"]
                if op["kind"] == "TOOL":
                    row["role"] = op["role"]
                    # Never attribute the previous command's I/O to a revised command.
                    if shared:
                        # The four clean A verifications have separate I/O observations.
                        # Attribute none of these deltas to a hypothetical folded execution.
                        readings = {}
                        for trace in traces:
                            feedback, sample = events[trace][offsets[trace]]
                            offsets[trace] += 1
                            check(sample["status"] == op["status"] and
                                  verification_feedback(name, graph, op, sample, feedback, captures),
                                  "different TVCache verification")
                            readings[trace] = [sample["read"], sample["write"]]
                        row["verification_sectors"] = readings
                    elif key != edit.get("branch") or n != edit["tool"]:
                        feedback, sample = samples[n-1]
                        check(sample["status"] == op["status"] and feedback == op["expected"],
                              "different sampling feedback")
                        row.update(read_sectors=sample["read"], write_sectors=sample["write"])
                steps.append(row)
        waves.append(dict(paths=paths, release=wave["release"]))
    if shared:
        for trace in ("t0", "t1", "t2", "t3"):
            check(offsets[trace] == len(events.pop(trace)), "unused verification steps")
        for extra in graph["supplements"]:
            events.pop(extra["id"], None)
    check(next(natural, None) is None and set(events) == ({"natural"} if strategy == "bpo" else set()),
          "unexpected sampling path")
    meta = dict(task=task(name), sample=SOURCES[name][0], scope=graph.get("scope", "c4"),
                graph=task(name) + "-" + graph["strategy"], digest=graph["digest"],
                image=graph["input"]["spec"]["image"]["digest"], waves=waves)
    if strategy == "patr":
        meta.update(winners=graph["winners"], comparisons=[graph["design"][f"g{i}-boundary"]["until"]
                    for i in range(len(waves))])
    if shared:
        choice = graph["design"]["t" + str(len(graph["requests"]))]
        meta.update(sources=graph["sources"], cuts=choice["cuts"], successors=choice["successors"],
                    supplements=[dict(r, passed=graph["scores"][p["id"]]["passed"])
                                 for r, p in zip(graph["requests"], (p for p in graph["supplements"]
                                                                     if not p["save"]), strict=True)])
    return meta, steps


def publish(name, root, *, graph=None):
    if graph is None:
        _, graph = bpo.frozen(origins(name)[1], task(name))
    strategy = graph["strategy"].removeprefix("rollout-")
    meta, steps = describe(name, graph)
    graphs, traces = root / "graphs" / strategy, root / "trajectories" / strategy
    for directory in (graphs, traces):
        directory.mkdir(parents=True, exist_ok=True)
    with (traces / f"{name}.jsonl").open("w") as stream:
        for step in steps:
            print(json.dumps(step, ensure_ascii=False), file=stream)
    (graphs / f"{name}.json").write_text(json.dumps(meta, indent=2) + "\n")


def trajectory(name, root=WORKLOADS, *, strategy="bpo"):
    with (root / f"trajectories/{strategy}/{name}.jsonl").open() as stream:
        return [json.loads(line) for line in stream]


def verify(name, *, graph=None, root=WORKLOADS, strategy="bpo"):
    info = json.loads((root / f"graphs/{strategy}/{name}.json").read_bytes())
    steps = trajectory(name, root, strategy=strategy)
    check(info["task"] == task(name) and info["sample"] == SOURCES[name][0]
          and info["graph"] == task(name) + "-rollout-" + strategy, "different trajectory")
    if graph is not None:
        check((info, steps) == describe(name, graph), "different frozen operations or sampled I/O")
    pending = iter(steps)
    saves, terminals, visited = set(), 0, set()
    check(len(info["waves"][-1]["paths"]) == 4, "missing four-way wave")
    waves = info["waves"]
    if strategy == "patr":
        check(1 <= len(waves) <= 4 and all(len(w["paths"]) == 4 for w in waves)
              and [p["save"] for w in waves for p in w["paths"] if p["save"]] ==
                  [r["parent"] for r in info["winners"]], "different PaTR generations")
    if strategy == "tvcache":
        trunk = [w["paths"][0] for w in waves[:3]]
        check([len(w["paths"]) for w in waves] == [1, 1, 1, 4]
              and [p["traces"] for p in trunk] == [[f"t{j}" for j in range(i, 4)] for i in range(3)]
              and [sum(p["tools"] for p in trunk[:i]) for i in (1, 2, 3)] == info["cuts"]
              and len(set(info["sources"])) == 4, "different TVCache tree")
    for wave_id, wave in enumerate(waves, 1):
        for path in wave["paths"]:
            key = path["id"]
            check(key not in visited and (path["parent"] is None if wave_id == 1 else path["parent"] in saves),
                  "wrong path or parent")
            visited.add(key)
            kinds = ["TOOL"] * path["tools"]
            if path["save"]:
                check(path["save"] == key and path["passed"] is None, "invalid save")
                saves.add(key)
            else:
                check(type(path["passed"]) is bool, "missing terminal verdict")
                kinds += ["ARTIFACT", "VERIFY"]
                terminals += 1
            for n, kind in enumerate(kinds, 1):
                row = next(pending, None)
                check(row and (row["wave"], row["branch"], row["step"], row["kind"]) == (wave_id, key, n, kind),
                      "wrong branch or operation order")
                check(row["command"].strip() and type(row["status"]) is int and row["timeout"] > 0,
                      "missing command or status")
        for key in wave["release"]:
            check(key in saves, "unknown release")
            saves.remove(key)
    count = {"bpo": 5, "patr": 3 * len(waves) + 1, "tvcache": 4}[strategy]
    check(next(pending, None) is None and not saves and terminals == count, "incomplete graph")
    return info


def export(name, dest):
    """Export the approved inventory with its exact verifier inputs into a fresh private directory."""
    source = origins(name)[1]
    check(dest.is_absolute() and dest.resolve() == dest and not dest.is_relative_to(WORKLOADS.parents[1])
          and not dest.exists() and not dest.is_symlink(), "use a new private directory outside the repository")
    with TemporaryDirectory(dir=dest.parent) as tmp:
        output = Path(tmp)
        for key in ("audit", "frozen"):
            shutil.copytree(source / key, output / key)
        if name == "cython":
            shutil.copyfile(source / "functions.json", output / "functions.json")
        if verifier := private_input(source, task(name)):
            (output / "verifier").mkdir()
            shutil.copyfile(verifier, output / "verifier" / verifier.name)
            private_input(output, task(name))
        _, graph = bpo.frozen(output, task(name))
        verify(name, graph=graph)
        dest.mkdir(mode=0o700)
        for item in output.iterdir():
            item.rename(dest / item.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("verify").add_argument("--raw", action="store_true")
    choice = actions.add_parser("export", aliases=["continue"])
    choice.add_argument("name", choices=SOURCES)
    choice.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.action == "continue":
        from evaluation.workloads.common.sampling.continuation import extend
        extend(args.name, args.output)
        print(args.output)
    elif args.action == "export":
        export(args.name, args.output)
        print(args.output)
    else:
        for name in SOURCES:
            policies = ["bpo"]
            graphs = {}
            if name in FOLLOWUPS:
                policies += ["patr", "tvcache"]
                if args.raw:
                    from evaluation.workloads.common.graphs.rollout_inventory import approved_inventory
                    graphs = {g["strategy"]: g for g in approved_inventory(execution(name)).values()}
            if args.raw:
                graphs["rollout-bpo"] = bpo.frozen(origins(name)[1], task(name))[1]
            for policy in policies:
                graph = graphs["rollout-" + policy] if args.raw else None
                info = verify(name, graph=graph, strategy=policy)
                print(name, policy, info["digest"], sum(p["tools"] for w in info["waves"] for p in w["paths"]), "tools")


if __name__ == "__main__":
    main()
