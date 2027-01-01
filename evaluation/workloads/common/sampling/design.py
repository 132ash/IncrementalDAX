"""Review completed tools before continuing a registered four-way sample.

Only a decision bound to the pending history can unblock a wave. Neither
review material nor the remainder of a donor path enters a model prompt.
"""
import asyncio
from itertools import combinations
import json
import os

from evaluation.workloads.common.graphs import shared_tree
from evaluation.workloads.runner.events import canonical, check, identity
from . import derived, shared


def context(g, key, pool):
    return dict(registration=g["registration_digest"], strategy=g["strategy"], donors=g["donors"],
                key=key, paths={name: dict(chain=row.get("chain", [name]), digest=identity(row["ops"]),
                                           tools=sum(o["kind"] == "TOOL" for o in row["ops"]))
                                for name, row in pool.items()})


def evidence(events):
    """Root device deltas are diagnostic only. Never treat them as bytes in a file."""
    rows = []
    for e in events:
        if e["kind"] != "TOOL":
            continue
        before, after = e["before"], e["after"]
        check(before["diskseq"] == after["diskseq"], "root changed during a TOOL")
        rows.append(dict(branch=e["branch_id"], event=e["event_id"], status=e["exit_code"],
                         read=after["read_sectors"] - before["read_sectors"],
                         write=after["write_sectors"] - before["write_sectors"]))
    return rows


def publish(path, data):
    """Publish one complete file without ever replacing an earlier decision."""
    import tempfile
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(canonical(data) + b"\n")
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, path)


def answer(base, response):
    """Read a review challenge or atomically supply a decision, without credentials."""
    from evaluation.workloads.common.graphs.rollout_inventory import check_registration
    from .flash import DESIGNED
    rows = check_registration(base, flash=True)
    check(rows[0]["schedule"] == DESIGNED, "expected a designed batch")
    pending = [f for r in rows for f in (base / "upstream/sample" / r["graph"] / "design").glob("*.request")
               if not f.with_suffix(".json").exists()]
    check(len(pending) == 1, "expected one open review")
    path, = pending
    request = json.loads(path.read_bytes())
    if response is None:
        print(json.dumps(request, ensure_ascii=False, indent=2))
        return
    check(isinstance(response, dict) and response.get("review") == request["review"], "stale review")
    check(isinstance(response.get("why"), str) and response["why"].strip(), "missing decision rationale")
    publish(path.with_suffix(".json"), response)


async def receive(engine, request):
    directory = engine.out / "design"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (request["key"] + ".request")
    publish(path, dict(request, review=identity(request), io=evidence(engine.rows)))
    print("Review", request["key"], identity(request), flush=True)
    ready = path.with_suffix(".json")
    while not ready.exists():
        await asyncio.sleep(0.5)
    return json.loads(ready.read_bytes())


def check_record(request, decision):
    check(decision["review"] == identity(request) and isinstance(decision["why"], str)
          and decision["why"].strip() and len(decision["why"]) <= 2048, "changed design or source history")


async def review(engine, key, pool):
    g = engine.graph
    request = context(g, key, pool)
    row = await receive(engine, request)
    check_record(request, row)
    g["design"][key] = row
    check("stop" not in row, "review stopped at " + key)
    return row


def verify(g, key, pool):
    row = g["design"][key]
    check_record(context(g, key, pool), row)
    return row


def check_journal(folder, graph, result):
    """The private decision must precede its consumers and follow the reviewed tools."""
    directory = folder / "design"
    check({p.name for p in directory.iterdir()} ==
          {k + ext for k in graph["design"] for ext in (".request", ".json")}, "unpaired review records")
    for key, row in graph["design"].items():
        request = json.loads((directory / (key + ".request")).read_bytes())
        io, digest = request.pop("io"), request.pop("review")
        check(digest == identity(request) == row["review"] and request["key"] == key
              and json.loads((directory / (key + ".json")).read_bytes()) == row,
              "unbound review decision")
        events = result["events"]
        expected = set()
        if graph["strategy"] == shared.BPO:
            expected.add("natural")
        elif graph["strategy"] == shared.PATR:
            limit = int(key[1]) + key.endswith("winner")
            expected.update(f"g{i}p{j}" for i in range(limit) for j in range(4))
        elif key.startswith("c"):
            expected.update(f"s0p{i}" for i in range(int(key[1:]) + 1))
        else:
            expected.update(name for name in graph["turns"]
                            if name.startswith("s") and int(name[1]) < int(key[1:]))
        check(io == evidence([e for e in events if e["branch_id"] in expected]), "changed review I/O")


def natural(g):
    if g.get("digests_only"):
        p = g["natural"]
    else:
        p, = g["waves"][0]["paths"]
        check(not g["waves"][0]["release"], "invalid natural release")
    check(p["id"] == "natural" and p["parent"] is p["save"] is None and
          g["endings"]["natural"] == "submitted", "expected a complete independent trunk")
    ops = shared.canonical_ops(g, p)
    if g.get("scope") in derived.SCOPES:
        derived.check_natural(g, ops)
    else:
        check(not any("reuse" in t for t in g["turns"]["natural"]), "unexpected natural donor")
    return dict(id="natural", ops=ops)


def cuts(row, donor):
    depths = row["cuts"]
    check(row.keys() == {"review", "why", "cuts"} and isinstance(depths, list)
          and 1 <= len(depths) <= 2 and all(type(n) is int and 0 < n < len(donor["ops"]) - 2 for n in depths)
          and depths == sorted(set(depths)), "cut needs a complete TOOL and remaining work")
    return [dict(parent=f"trunk{i}", depth=n, prefix_digest=identity(donor["ops"][:n]),
                 branches=4 // len(depths), reason="T" + str(n)) for i, n in enumerate(depths)]


def audit_bpo(g, partial):
    from .rollout import bpo_children
    if partial and not g["waves"]:
        return
    donor = natural(g)
    waves = g["waves"][0 if g.get("digests_only") else 1:]
    if partial and not waves:
        return
    check(set(g["design"]) == {"cuts"}, "unexpected BPO design")
    selected = cuts(verify(g, "cuts", {"natural": donor}), donor)
    held = [row["parent"] for row in selected]
    check(g["candidates"] == selected and len(waves) <= len(held) + 2, "changed BPO cuts")
    start = 0
    for i, wave in enumerate(waves[:len(held)+1]):
        path, = wave["paths"]
        name = f"trunk{i}"
        end = selected[i]["depth"] if i < len(held) else len(donor["ops"])
        check((path["id"], path["parent"], path["save"]) ==
              (name, held[i-1] if i else None, name if i < len(held) else None)
              and not wave["release"], "changed natural trunk layout")
        actual, expected = shared.canonical_ops(g, path), donor["ops"][start:end]
        check(len(actual) == len(expected) and all(shared.same_step(g, a, b)
              for a, b in zip(actual, expected, strict=True)),
              "changed natural trunk or delivery")
        check([t.get("reuse") for t in g["turns"][name]] ==
              [shared.reference(donor, j) for j in range(start, min(end, len(donor["ops"])-1))],
              "changed natural references")
        start = end
    if partial and len(waves) <= len(held) + 1:
        return
    children = waves[-1]
    check(len(waves) == len(held) + 2 and g["selected"] == children["release"] == held
          and [(p["id"], p["parent"]) for p in children["paths"]] == bpo_children(g["schedule"], held)
          and all(not p["save"] and not any("reuse" in t for t in g["turns"][p["id"]])
                  for p in children["paths"]), "wrong designed BPO siblings")


def parent_pool(parent, chain, ops):
    return {parent or "root": dict(chain=chain, ops=ops)}


def boundary(row, start, gen):
    n = row["until"]
    check(row.keys() == {"review", "why", "until"} and
          (n is None if gen == 3 else type(n) is int and n > start), "invalid PaTR comparison boundary")
    return n


def cohort(g, paths, chain, ancestor, until):
    pool = {}
    for p in paths:
        name = p["id"]
        tools = [o for o in shared.canonical_ops(g, p) if o["kind"] == "TOOL"]
        ops = ancestor + tools
        submitted = g["endings"].get(name) == "submitted"
        check((until is None or len(ops) < until) if submitted else len(ops) == until,
              "wrong PaTR stop")
        # Only information through this boundary is visible at comparison.
        pool[name] = dict(ops=ops, chain=chain+[name])
    return pool


def winner(g, row, pool):
    check(row.keys() == {"review", "why", "winner", "progress", "reasons"} and
          row["progress"].keys() == row["reasons"].keys() == pool.keys(), "missing PaTR comparison")
    choices = []
    for name, path in pool.items():
        rank = row["progress"][name]
        check(isinstance(row["reasons"][name], str) and row["reasons"][name].strip(), "missing PaTR rationale")
        if rank is not None:
            check(g["endings"].get(name) != "submitted" and type(rank) is int and rank >= 0,
                  "ineligible PaTR parent")
            choices.append((rank, path["ops"][-1]["status"] == 0, -int(name[-1]), name))
    chosen = row["winner"]
    check(chosen == (max(choices)[-1] if choices else None), "wrong PaTR winner or tie break")
    if chosen:
        return dict(parent=chosen, prefix_digest=identity(pool[chosen]["ops"]), reason=row["reasons"][chosen])


def audit_patr(g, partial):
    chain, ancestor, winners, keys = [], [], [], set()
    parent = None
    for gen, wave in enumerate(g["waves"]):
        paths = wave["paths"]
        check(gen < 4 and (gen == 0 or parent) and wave["release"] == ([parent] if parent else [])
              and [(p["id"], p["parent"]) for p in paths] == [(f"g{gen}p{i}", parent) for i in range(4)],
              "wrong designed PaTR wave")
        key = f"g{gen}-boundary"
        keys.add(key)
        until = boundary(verify(g, key, parent_pool(parent, chain, ancestor)), len(ancestor), gen)
        pool = cohort(g, paths, chain, ancestor, until)
        key = f"g{gen}-winner"
        keys.add(key)
        choice = winner(g, verify(g, key, pool), pool)
        parent = choice and choice["parent"]
        if parent:
            winners.append(choice)
            chain, ancestor = pool[parent]["chain"], pool[parent]["ops"]
        for p in paths:
            name = p["id"]
            expected = "expand" if name == parent else "finish" if g["endings"][name] == "submitted" else "prune"
            check(p["decision"] == expected and p["save"] == (name if name == parent else None),
                  "changed PaTR expansion or pruning")
    check(g["winners"] == winners and (partial or g["waves"] and not parent and set(g["design"]) == keys),
          "incomplete designed PaTR")


def supplement(row, pool, previous):
    source, depth, reason = row["source"], row["depth"], row["reason"]
    keep = {}
    if "retain" in row:
        check(not previous and depth == 0 and type(row["retain"]) is int and row["retain"] > 0,
              "only the first fresh TVCache path can reserve checkpoints")
        keep["retain"] = row["retain"]
    check(row.keys() == {"review", "why", "source", "depth", "reason", *keep} and type(depth) is int
          and len(previous) < 4 and ((depth == 0 and source is None and reason == "root") or
          (source in pool and 0 < depth < len(pool[source]["ops"]) - 2 and reason in ("early", "middle", "deep"))),
          "invalid TVCache supplement")
    digest = identity(pool[source]["ops"][:depth] if source else [])
    check(all(r["prefix_digest"] != digest for r in previous), "repeated TVCache prefix")
    return dict(source=source, depth=depth, reason=reason, prefix_digest=digest, **keep)


def tree(row, pool):
    """Test only the named paths. Never search for or rank replacements."""
    names = row["sources"]
    # The original C4 journal names the execution and artifact explicitly.
    first, progress = ("first_pack", "packed") if "first_pack" in row else ("first_attempt", "progress")
    check(row.keys() == {"review", "why", "sources", "cuts", first, progress, "successors"}
          and len(names) == len(set(names)) == 4 and set(names) <= pool.keys(), "invalid TVCache donors")
    paths = [dict(id=f"t{i}", ops=pool[name]["ops"]) for i, name in enumerate(names)]
    waves = shared_tree.fold(paths)
    check(shared_tree.expand(waves) == paths, "changed TVCache source")
    forks = [w["paths"][0] for w in waves[:3]]
    depths, prefix = [], []
    for node in forks:
        prefix += node["ops"]
        depths.append(len(prefix))
    lo, mid, hi = depths
    check(row["cuts"] == depths and 0 < lo < mid < hi and all(o["kind"] == "TOOL" for o in prefix),
          "wrong TVCache cut depths")
    # Name t0 at the early split, t1 in the middle, t2/t3 at the deep split.
    check([n["traces"] for n in forks] == [[f"t{j}" for j in range(i, 4)] for i in range(3)],
          "order sources by fork depth")
    totals = [len(p["ops"]) - 2 for p in paths]
    check(3*lo <= min(totals[0], max(totals[1:])) and 2*hi >= max(totals[2:]),
          "early/late TVCache ratios")
    start, done = row[first], row[progress]
    check(type(start) is int and type(done) is int and lo < start <= done <= hi
          and prefix[done-1]["status"] == 0, "missing reviewed execution boundary")
    # A monitored directory gives independent negative evidence of replacement.
    # An unobserved output needs semantic evidence in the signed-off review.
    version = prefix[done-1].get("c4_frontier", {}).get("observed")
    if version:
        check(all(o["c4_frontier"]["observed"] == version for o in prefix[done:]),
              "shards changed before deep split")
    check(len(row["successors"]) == 2 and all(isinstance(s, str) and s.strip() for s in row["successors"])
          and len(set(row["successors"])) == 2, "missing two solving actions")
    for i, j in combinations(range(4), 2):
        cut = depths[i]
        a, b = [[op["command"].strip() for op in paths[k]["ops"][cut:-2]] for k in (i, j)]
        check(a and b and a[0] != b[0] and not shared_tree._subsequence(a, b)
              and not shared_tree._subsequence(b, a), "skip-only or feedback-only TVCache split")
    shape = dict(roots=1, traces=4, covered=4, nested=True, fork_depths=depths,
                 prefix_digests=[identity(prefix[:d]) for d in depths],
                 pairs_by_depth={lo: 3, mid: 2, hi: 1}, tools_by_trace={p["id"]: n for p, n in zip(paths, totals)},
                 early_forks=[dict(node=forks[0]["id"], depth=lo)],
                 deep_forks=[dict(node=forks[2]["id"], depth=hi, execution_depth=done,
                                  successors=row["successors"])], meets_target=True)
    return dict(waves=waves, sources=names, shape=shape, request=None)


def tv_plan(g, pool, i):
    row = verify(g, f"t{i}", pool)
    if "sources" in row:
        return tree(row, pool)
    return dict(sources=[], request=supplement(row, pool, g["requests"][:i]))


async def bpo(s, engine):
    """Finish the isolated natural solve before deciding on any save."""
    from .rollout import bpo_children
    g = engine.graph
    g.update(candidates=[], selected=[])

    async def solve(p):
        await s.session.path(p)
        await s.finish(p)
    async def discover(p):
        if g.get("scope") not in derived.SCOPES:
            return await solve(p)
        seed = derived.load(engine.out.parents[2], g)
        await s.provider._catalog()
        if g["scope"] in derived.PARTIAL:
            await s.session.path(p, donor=seed, depth=len(seed["ops"]))
        else:
            await s.session.path(p, donor=seed, confirm=True)
        await s.finish(p)
    paths = await engine.wave([("natural", None, discover)])
    await engine.close_wave(paths)
    donor = natural(g)
    decision = await review(engine, "cuts", {"natural": donor})
    g["candidates"] = cuts(decision, donor)
    held = []
    for i in range(len(g["candidates"]) + 1):
        name = f"trunk{i}"
        cut = g["candidates"][i] if i < len(g["candidates"]) else None

        async def rebuild(p):
            await s.session.path(p, donor=donor, confirm=True, until=cut and cut["depth"])
            if not cut:
                await s.finish(p)
                check(shared.canonical_ops(g, p.path)[-2:] == donor["ops"][-2:]
                      and s.scores[p.name] == s.scores["natural"], "changed natural delivery")
        paths = await engine.wave([(name, held[-1] if held else None, rebuild)])
        await engine.close_wave(paths, [name] if cut else [])
        if cut:
            held.append(name)
    g["selected"] = held
    paths = await engine.wave([(name, parent, solve) for name, parent in bpo_children(g["schedule"], held)])
    await engine.close_wave(paths, release=held)


async def start_generation(s, engine, parent, gen):
    chain = [w["parent"] for w in engine.graph["winners"]]
    ops = s.lineage[parent]
    row = await review(engine, f"g{gen}-boundary", parent_pool(parent, chain, ops))
    return boundary(row, len(ops), gen)


async def end_generation(s, engine, parent, gen, paths, until):
    g = engine.graph
    chain = [w["parent"] for w in g["winners"]]
    pool = cohort(g, paths, chain, s.lineage[parent], until)
    row = await review(engine, f"g{gen}-winner", pool)
    return winner(g, row, pool)
