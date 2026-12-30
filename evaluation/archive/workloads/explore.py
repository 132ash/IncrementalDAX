"""Four successive checkpoints with sibling branches, cached prefixes or score selection."""
from importlib import import_module

from evaluation.archive.workloads.online import Cache
from evaluation.archive.workloads.record import _exec, _score_digest, _winner
from evaluation.workloads.runner.decisions import audit_cache
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import EXPLORE_STRATEGIES, EXPLORE_TASKS

STAGES = range(4)
CUTS = [f"cut{s}" for s in STAGES]
CAPACITY = {"explore-bpo": 8, "explore-tvcache": 4, "explore-patr": 2}
CACHE = dict(slots=3, bytes_limit=65536, policy="cumulative tool time")


def _task(graph):
    check(graph["task"] in EXPLORE_TASKS and graph["strategy"] in EXPLORE_STRATEGIES
          and graph.get("origin") == "controlled", "unknown exploration task or policy")
    return import_module(f"evaluation.workloads.tasks.{graph['task']}.explore")


def _waves(strategy):
    # Each stage is prepared once. All policies run the same eight (stage, option)
    # pairs, but only PATR carries the previous winning solution into preparation.
    if strategy == "explore-bpo":
        yield from STAGES
        yield [(s, i) for s in STAGES for i in range(2)]
    elif strategy == "explore-tvcache":
        yield from range(3)
        yield [(0, 0), (0, 1), (1, 0), (2, 0)]
        yield 3
        yield [(1, 1), (2, 1), (3, 0), (3, 1)]
    else:
        for s in STAGES:
            yield s
            yield [(s, 0), (s, 1)]


def _lookup(cache, commands):
    state, hits, turns = cache.initial, [], []
    for command in commands:
        entry = cache.lookup(state, [command])
        check(entry is not None, "missing prefix")
        turns.append(dict(state=state, commands=[[None, command]], hit=entry.key, ns=0))
        hits.append(entry)
        state = entry.key
    parent, missing = cache.restore(hits)
    check(parent is not None and not missing, "missing cached checkpoint")
    return parent, turns


async def collect(engine, *, agent=None):
    graph = engine.graph
    task, strategy = (agent, agent.policy) if agent else (_task(graph), graph["strategy"])
    tv, select = strategy == "explore-tvcache", strategy == "explore-patr"
    graph["capacity"] = CAPACITY[strategy]
    commands = [] if agent else [task.prepare(s) for s in STAGES]
    if tv:
        state, cost, batch = graph["input"]["input_digest"], 0, 0
        cache = Cache(state, commands, slots=CACHE["slots"], bytes_limit=CACHE["bytes_limit"])
        graph.update(opening=commands, cache=CACHE.copy(), batches=[4, 4])

    async def finish(path, s, i):
        await _exec(path, task.artifact(), "ARTIFACT")
        result = await _exec(path, task.verify(s, i), "VERIFY")
        check(result["exit_code"] == 0, f"incorrect solution for {path.name}")

    parent = None
    for step in _waves(strategy):
        if isinstance(step, int):
            label = CUTS[step]

            async def prepare(path):
                if agent:
                    await agent.pick(path, step, "publish")
                    commands.append(task.prepare(step))
                await _exec(path, commands[step])

            paths = await engine.wave([(label, parent, prepare)])
            command = commands[step]
            release = [parent] if select and parent else []
            if tv:
                path = paths[0].path
                cost += engine.rows[-1]["elapsed_ns"]
                if agent:
                    cache.allowed = tuple(commands)
                victim = cache.remember(state, command, path["ops"][-1]["feedback"], cost, label)
                state = cache.lookup(state, [command]).key
                path.update(cache_key=state, observed_cost_ns=cost, evicted=victim)
                if victim:
                    release.append(victim)
            await engine.close_wave(paths, [label], release)
            parent = label
            continue

        options = {f"s{s}p{i}": (s, i) for s, i in step}
        turns = {}

        async def candidate(path):
            s, i = options[path.name]
            if tv:
                path.path["cached_turns"] = turns[path.name]
            if agent:
                await agent.pick(path, s, "solve", i)
            await _exec(path, task.solve(s, i))
            if select:
                result = await _exec(path, task.score(s, i), "SCORE")
                path.path.update(rank=int(result["stdout"]), score=[1])
            if not select or s == STAGES[-1]:
                await finish(path, s, i)

        jobs = []
        for name, (s, _) in options.items():
            ancestor = CUTS[s]
            if tv:
                ancestor, turns[name] = _lookup(cache, commands[:s + 1])
            jobs.append((name, ancestor, candidate))
        paths = await engine.wave(jobs)
        if tv:
            engine.current["batch"] = batch
            await engine.close_wave(paths, release=CUTS[1:] if batch else [])
            batch += 1
        elif select:
            winner = _winner([p.path for p in paths])
            engine.current["selected"] = winner
            saves = []
            if parent != CUTS[-1]:
                saves.append(winner)
                for p in paths:
                    p.path["decision"] = "continue" if p.name == winner else "prune"
                    if p.name != winner:
                        await finish(p, *options[p.name])
            await engine.close_wave(paths, saves, [parent])
            parent = winner
        else:
            await engine.close_wave(paths, release=CUTS)


def _audit_path(graph, path, label, parent, save, actions):
    check((path["id"], path["parent"], path["save"]) == (label, parent, label if save else None),
          "wrong exploration branch")
    for op, action in zip(path["ops"], actions, strict=True):
        status = op["status"] if graph.get("digests_only") else op["feedback"]["exit_code"]
        check((op["kind"], op["command"]) == action and op["timeout"] == 900 and not op.get("stdin")
              and status == 0 and not op.get("feedback", {}).get("stderr") and "recompute" not in op,
              "wrong exploration action")


def audit(graph):
    audit_schedule(graph, _task(graph), graph["strategy"])


def audit_schedule(graph, task, strategy):
    tv, select = strategy == "explore-tvcache", strategy == "explore-patr"
    check(graph["capacity"] == CAPACITY[strategy], "wrong exploration width")
    commands = [task.prepare(s) for s in STAGES]
    if tv:
        check(graph["opening"] == commands and graph["cache"] == CACHE and graph["batches"] == [4, 4],
              "wrong exploration cache")
        audit_cache(graph)
        cost, batch = 0, 0
    else:
        check(not {"opening", "cache", "batches"} & graph.keys(), "unexpected cache configuration")
    parent = None
    for wave, step in zip(graph["waves"], _waves(strategy), strict=True):
        paths = wave["paths"]
        prefix = isinstance(step, int)
        check(("batch" in wave) == (tv and not prefix)
              and ("selected" in wave) == (select and not prefix), "wrong frontier metadata")
        for p in paths:
            check(("cached_turns" in p) == (tv and not prefix)
                  and ("cache_key" in p) == ("evicted" in p) == ("observed_cost_ns" in p) == (tv and prefix)
                  and ("rank" in p) == ("score" in p) == (select and not prefix),
                  "wrong exploration metadata")
        if prefix:
            p, = paths
            _audit_path(graph, p, CUTS[step], parent, True, [("TOOL", commands[step])])
            release = [parent] if select and parent else []
            check("decision" not in p, "unexpected prefix decision")
            if tv:
                victim = CUTS[0] if step == STAGES[-1] else None
                check(type(p["observed_cost_ns"]) is int and p["observed_cost_ns"] > cost
                      and p["evicted"] == victim, "wrong cache eviction")
                cost = p["observed_cost_ns"]
                release = [victim] if victim else []
            parent = CUTS[step]
        else:
            if select:
                winner = _winner(paths)
                check(wave["selected"] == winner, "wrong selected candidate")
                release, parent = [parent], winner
            elif tv:
                check(wave["batch"] == batch, "wrong request batch")
                release = CUTS[1:] if batch else []
                batch += 1
            else:
                release = CUTS
            for p, (s, i) in zip(paths, step, strict=True):
                actions = [("TOOL", task.solve(s, i))]
                keep = select and s < STAGES[-1] and p["id"] == winner
                if select:
                    actions.append(("SCORE", task.score(s, i)))
                    check(type(p["rank"]) is int and p["score"] == [1] and len(p["ops"]) >= 2
                          and p["ops"][1]["expected"] == _score_digest(graph["input"]["cwd"], p["rank"]),
                          "invalid candidate score")
                if tv:
                    turns = p["cached_turns"]
                    check(len(turns) == s + 1 and all(t["hit"] and t["ns"] == 0
                          and t["commands"] == [[None, commands[k]]] for k, t in enumerate(turns)),
                          "wrong cached request")
                if select and s < STAGES[-1]:
                    check(p["decision"] == ("continue" if keep else "prune"), "wrong selection")
                else:
                    check("decision" not in p, "unexpected decision")
                if not keep:
                    actions.extend([("ARTIFACT", task.artifact()), ("VERIFY", task.verify(s, i))])
                _audit_path(graph, p, f"s{s}p{i}", CUTS[s], keep, actions)
        check(wave["release"] == release, "wrong exploration release")
