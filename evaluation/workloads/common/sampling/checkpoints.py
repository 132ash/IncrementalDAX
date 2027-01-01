"""Keep real A checkpoints when no existing raw TVCache prefix can be rebuilt."""
from evaluation.workloads.runner.events import check, identity
from . import design, shared


def active(graph):
    requests = graph.get("requests")
    return bool(requests and "retain" in requests[0])


def checkpoint(row, current):
    until = row["until"]
    check(row.keys() == {"review", "why", "until"} and
          (until is None or type(until) is int and until > current), "invalid next TVCache checkpoint")
    return until


def context(name, ops):
    return {name: dict(chain=[f"s0p{i}" for i in range(int(name[3:]) + 1)], ops=ops)}


def prefix(graph, path):
    """Expand an actual parent chain without turning ancestors into new TOOLs."""
    if not path["parent"]:
        return []
    segments = (graph["supplements"] if graph.get("digests_only") else
                [p for wave in graph["waves"] for p in wave["paths"]])
    saved = {p["id"]: p for p in segments if p["save"]}
    chain = []
    parent = path["parent"]
    while parent:
        segment = saved.pop(parent)
        chain.append(shared.canonical_ops(graph, segment))
        parent = segment["parent"]
    return [op for ops in reversed(chain) for op in ops]


def state(graph, paths):
    """Validate the actual ancestry, all save decisions, and the next caller."""
    held = {}
    key = set()
    parent, until = None, graph["requests"][0]["retain"]
    i, n = 0, 0
    for path in paths:
        name = f"s0p{n}" if i == 0 else f"s{i}"
        if i:
            req = graph["requests"][i]
            parent = held[req["depth"]]
            check(req["source"] == "extra/s0" and
                  identity(prefix(graph, path)) == req["prefix_digest"], "different retained prefix")
        check((path["id"], path["parent"]) == (name, parent)
              and not any("reuse" in t for t in graph["turns"].get(name, [])),
              "unexpected retained parent or repeated decision")
        ops = prefix(graph, path) + shared.canonical_ops(graph, path)
        depth = sum(o["kind"] == "TOOL" for o in ops)
        if path["save"]:
            check(i == 0 and path["save"] == name and depth == len(ops) == until, "wrong retained cut")
            held[depth] = parent = name
            k = "c" + str(n)
            if k in graph["design"]:
                until = checkpoint(design.verify(graph, k, context(name, ops)), depth)
                key.add(k)
            else:
                check(path is paths[-1], "unreviewed checkpoint")
            n += 1
        else:
            check(i or until is None or depth < until, "missing TVCache checkpoint")
            i += 1
            parent = None
    return i, held, key


def audit(graph, paths, *, partial):
    extras = [p for p in paths if p["id"].startswith("s")]
    finals = paths[len(extras):]
    count, held, keys = state(graph, extras)
    requests = len(graph["requests"])
    check(graph["layout"] == ("offline" if graph.get("digests_only") else "independent")
          and 1 <= requests <= graph["limits"]["max_supplements"] and count <= requests
          and (partial or requests == count and len(keys) == len(held)), "incomplete checkpointed supplements")
    if finals or not partial:
        check([p["id"] for p in finals] == [f"t{i}" for i in range(4)]
              and all(not p.get("parent") and not p.get("save") for p in finals)
              and len(graph["sources"]) == len(set(graph["sources"])) == 4, "wrong verification VMs")
    if not graph.get("digests_only"):
        waves = graph["waves"]
        check([len(w["paths"]) for w in waves] == [1]*len(extras) + ([4] if finals else []),
              "unexpected verification waves")
        for wave in waves:
            last = wave["paths"][0]["id"] == f"s{graph['limits']['max_supplements']-1}"
            check(wave["release"] == (list(held.values()) if last else []), "unverified supplement release")


async def collect(session, engine, req, index):
    """Finish the first path, then restore only explicitly selected ancestors."""
    graph = session.graph
    parent, until = None, req.get("retain")
    if index:
        check(req["source"] == "extra/s0", "expected the new complete source")
        parent = session.checkpoints[req["depth"]]
        check(identity(session.s.lineage[parent]) == req["prefix_digest"], "different source at restore")
    else:
        session.checkpoints = {}
    n = 0
    while True:
        name = f"s{index}" if index else f"s0p{n}"

        async def solve(p):
            await session.path(p, depth=req["depth"], until=until)
            if name in session.s.endings:
                await session.s.finish(p)

        paths = await engine.wave([(name, parent, solve)])
        if name in session.s.endings:
            last = index + 1 == graph["limits"]["max_supplements"]
            await engine.close_wave(paths, release=list(session.checkpoints.values()) if last else [])
            return paths[0].path
        await engine.close_wave(paths, [name])
        ops = session.s.lineage[name]
        check(len(ops) == until, "wrong checkpoint depth")
        session.checkpoints[until] = parent = name
        row = await design.review(engine, "c" + str(n), context(name, ops))
        until = checkpoint(row, len(ops))
        n += 1
