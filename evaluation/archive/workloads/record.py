"""Record real, controlled tool workflows on A. No model calls or invented observations."""
from hashlib import sha256
import json

from evaluation.archive.workloads.online import Cache
from evaluation.workloads.runner.decisions import audit_cache
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.policy import EXPLORE_STRATEGIES
from evaluation.workloads.tasks.c4 import reference as c4, c4_release
from evaluation.workloads.tasks.hf import reference as hf
from evaluation.workloads.tasks.sqlite import reference as sqlite

TASKS = {"hf": hf, "c4": c4, "sqlite": sqlite}


async def _exec(path, command, kind="TOOL"):
    result = await path.exec(command, kind)
    check(result["exit_code"] in ((0, 1) if kind == "VERIFY" else (0,))
          and not result["stderr"], f"{path.name}: {kind} failed")
    return result


async def _close(path, task):
    await _exec(path, task.artifact(), "ARTIFACT")
    await _exec(path, task.verify(), "VERIFY")


def _winner(paths):
    # Stable tie break in frontier order. Never choose by runtime.
    return max(paths, key=lambda path: path["rank"])["id"]


def _score_digest(cwd, rank):
    # Each controlled scorer prints one integer and leaves the persistent
    # shell's cwd and options untouched. Match guest_shell's boundary evidence.
    state = sha256(json.dumps([cwd, False, False, True]).encode()).hexdigest()
    return identity(dict(exit_code=0, signal=None, timed_out=False, shell_state_id=state,
                         stdout_truncated=False, stderr_truncated=False, stderr="", stdout=f"{rank}\n"))


async def collect(engine):
    graph = engine.graph
    if graph["strategy"] in EXPLORE_STRATEGIES:
        from evaluation.archive.workloads.explore import collect as explore
        return await explore(engine)
    task = TASKS[graph["task"]]
    strategy = graph["strategy"]
    if strategy == "bpo-release":
        check(task is c4, "release study requires C4")
        graph["capacity"] = c4_release.RELEASES * len(c4_release.LIMITS)
        for jobs, release in c4_release.waves():
            actions = {name: ops for name, _, _, ops in jobs}

            async def deliver(path):
                for kind, command in actions[path.name]:
                    result = await _exec(path, command, kind)
                    check(result["exit_code"] == 0, "incorrect release")

            paths = await engine.wave([(name, parent, deliver) for name, parent, _, _ in jobs])
            await engine.close_wave(paths, [s for _, _, s, _ in jobs if s], release)
        return
    tv, select = strategy == "tvcache", strategy == "patr"
    commands = [task.setup(), task.refine()]
    if tv:
        state = graph["input"]["input_digest"]
        cache = Cache(state, commands, slots=1, bytes_limit=65536)
        graph.update(opening=commands, cache=dict(slots=1, bytes_limit=cache.limit,
                                                 policy="cumulative tool time"), batches=[2, 2])
        decisions, cost = [], 0

    # Two natural BPO cuts. PATR starts its four candidates after ingestion.
    parent = None
    for number, command in enumerate(commands[:1] if select else commands):
        label = f"cut{number}"
        async def prefix(path):
            await _exec(path, command)

        paths = await engine.wave([(label, parent, prefix)])
        release = []
        if tv:
            path = paths[0].path
            cost += engine.rows[-1]["elapsed_ns"]
            obs = path["ops"][0]["feedback"]
            victim = cache.remember(state, command, obs, cost, label)
            entry = cache.lookup(state, [command])
            path.update(cache_key=entry.key, observed_cost_ns=cost, evicted=victim)
            if victim:
                release.append(victim)
            decisions.append(dict(state=state, commands=[[None, command]], hit=entry.key, ns=0))
            state = entry.key
        await engine.close_wave(paths, [label], release)
        parent = label

    if tv:
        parent, missing = cache.restore([cache.lookup(d["state"], [cmd])
                                         for d, cmd in zip(decisions, commands, strict=True)])
        check(parent == "cut1" and not missing, "missing complete cached prefix")

    async def candidate(path):
        i = int(path.name[1:])
        if tv and i:
            path.path["cached_turns"] = decisions
        await _exec(path, task.solve(i))
        if select:
            result = await _exec(path, task.score(), "SCORE")
            rank = int(result["stdout"])
            # score records probe success like the other strategies. Rank is
            # the observed application value, not the probe's exit status.
            path.path.update(rank=rank, score=[int(result["exit_code"] == 0)])
        else:
            await _close(path, task)

    for batch, indexes in enumerate(((0, 1), (2, 3)) if tv else (range(4),)):
        paths = await engine.wave([
            (f"p{i}", "cut0" if strategy == "bpo" and i % 2 == 0 else parent, candidate)
            for i in indexes
        ])
        if tv:
            engine.current["batch"] = batch
            await engine.close_wave(paths, release=["cut1"] if batch else [])
        elif not select:
            await engine.close_wave(paths, release=["cut0", "cut1"])
        else:
            winner = _winner([p.path for p in paths])
            for p in paths:
                p.path["decision"] = "expand" if p.name == winner else "prune"
                if p.name != winner:
                    await _close(p, task)
            await engine.close_wave(paths, [winner], ["cut0"])

            async def finish(p):
                await _exec(p, task.finish(int(p.name[1:])))
                await _close(p, task)

            children = await engine.wave([(f"f{i}", winner, finish) for i in range(2)])
            await engine.close_wave(children, release=[winner])


def audit(graph):
    """Reconstruct the exact cuts, candidate commands, selection and release order."""
    task = TASKS[graph["task"]]
    strategy, waves = graph["strategy"], graph["waves"]
    if strategy == "bpo-release":
        check(task is c4 and graph.get("origin") == "controlled"
              and graph["capacity"] == c4_release.RELEASES * len(c4_release.LIMITS), "invalid release")
        for wave, (jobs, release) in zip(waves, c4_release.waves(), strict=True):
            check(wave["release"] == release, "wrong release roots")
            for p, (name, parent, save, ops) in zip(wave["paths"], jobs, strict=True):
                check((p["id"], p["parent"], p["save"]) == (name, parent, save)
                      and not {"decision", "cached_turns", "cache_key"} & p.keys(), "wrong release branch")
                for op, action in zip(p["ops"], ops, strict=True):
                    check((op["kind"], op["command"]) == action and op["timeout"] == 900
                          and not op.get("stdin") and not op.get("feedback", {}).get("stderr")
                          and (op["status"] if graph.get("digests_only") else op["feedback"]["exit_code"]) == 0,
                          "wrong release action")
        return
    tv, select = strategy == "tvcache", strategy == "patr"
    check(graph.get("origin") == "controlled" and strategy in ("bpo", "patr", "tvcache")
          and graph["capacity"] == 4 and len(waves) == (4 if tv else 3), "controlled graph")
    if tv:
        check(graph["opening"] == [task.setup(), task.refine()] and graph["batches"] == [2, 2]
              and graph["cache"] == dict(slots=1, bytes_limit=65536, policy="cumulative tool time"),
              "controlled prefix")
        audit_cache(graph)
    else:
        check(all("cached_turns" not in path and "cache_key" not in path
                  for wave in waves for path in wave["paths"]), "unexpected cache")

    def verify_path(path, label, parent, save, commands, terminal=False):
        check((path["id"], path["parent"], path["save"]) == (label, parent, label if save else None),
              "wrong controlled path")
        if terminal:
            commands += [("ARTIFACT", task.artifact()), ("VERIFY", task.verify())]
        check([(op["kind"], op["command"]) for op in path["ops"]] == commands, "changed task action")
        for op in path["ops"]:
            code = op["status"] if graph.get("digests_only") else op["feedback"]["exit_code"]
            check(code in ((0, 1) if op["kind"] == "VERIFY" else (0,)) and op["timeout"] == 900
                  and not op.get("stdin") and not op.get("feedback", {}).get("stderr"),
                  "unexpected controlled action status")

    first, = waves[0]["paths"]
    verify_path(first, "cut0", None, True, [("TOOL", task.setup())])
    if not select:
        second, = waves[1]["paths"]
        verify_path(second, "cut1", "cut0", True, [("TOOL", task.refine())])
    frontier = waves[1]["paths"] if select else [p for w in waves[2:] for p in w["paths"]]
    check(len(frontier) == 4, "missing candidate")
    if select:
        check(all(type(p["rank"]) is int and p["score"] == [1] for p in frontier), "invalid rank")
        winner = _winner(frontier)
    for i, path in enumerate(frontier):
        parent = "cut0" if select or (not tv and i % 2 == 0) else "cut1"
        ops = [("TOOL", task.solve(i))]
        keep = select and path["id"] == winner
        if select:
            ops.append(("SCORE", task.score()))
            check(path["decision"] == ("expand" if keep else "prune"), "changed selection")
        if tv:
            turns = path.get("cached_turns", [])
            check(len(turns) == (2 if i else 0)
                  and all(t["ns"] == 0 and t["hit"] for t in turns), "lost prefix")
        verify_path(path, f"p{i}", parent, keep, ops, not keep)
    if select:
        for path in frontier:
            check(path["ops"][1]["expected"] == _score_digest(graph["input"]["cwd"], path["rank"]),
                  "score mismatch")
        check(len(waves[2]["paths"]) == 2 and max(p["rank"] for p in frontier) > 0, "invalid winner")
        for i, path in enumerate(waves[2]["paths"]):
            verify_path(path, f"f{i}", winner, False, [("TOOL", task.finish(i))], True)
        releases = [[], ["cut0"], [winner]]
    elif tv:
        releases = [[], ["cut0"], [], ["cut1"]]
    else:
        releases = [[], [], ["cut0", "cut1"]]
    check([w["release"] for w in waves] == releases, "wrong controlled releases")
