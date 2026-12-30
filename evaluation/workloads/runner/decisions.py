"""Audit the sampled policy without asking a model or changing a replay."""

from collections import Counter

from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.policy import EXPLORE_STRATEGIES, EXPLORE_TASKS, LEGACY_CONTROLLED


LONG_LIMIT = 34


def long_selection():
    return dict(prefix=1, rounds=list(range(4, LONG_LIMIT, 3)), minimum=1,
                keep=2, expand=2, tie="path index")


def select_long(scores):
    """Retain at most two passing parents, in original order, for two forks each."""
    ranked = sorted((i for i, s in enumerate(scores) if s >= 1), key=lambda i: (-scores[i], i))
    return [2 if i in ranked[:2] else 0 for i in range(len(scores))]


def audit_long(graph):
    from evaluation.archive.workloads import checks

    rule = long_selection()
    check(graph["task"] == "ruff" and graph["capacity"] == 4
          and graph["turn_limit"] == LONG_LIMIT and graph["selection"] == rule, "wrong long PATR rule")
    parents, start = [None], 0
    stops = [rule["prefix"], *rule["rounds"], LONG_LIMIT]
    for level, wave in enumerate(graph["waves"]):
        paths = wave["paths"]
        check(level < len(stops) and parents == [p["parent"] for p in paths]
              and wave["release"] == list(dict.fromkeys(k for k in parents if k)), "long PATR frontier")
        stop = stops[level]
        active = []
        for i, p in enumerate(paths):
            ops = p["ops"]
            waits = [o["turn"] for o in ops if o["kind"] == "WAIT"]
            scored = [o for o in ops if o["kind"] == "SCORE"]
            check(p["id"] == f"g{level}r{i}" and waits and waits[-1] <= stop
                  and waits == list(range(start + 1, waits[-1] + 1)), "long PATR turns")
            terminal = bool(p.get("terminal"))
            check(bool(p["save"]) != terminal and
                  [o["kind"] for o in ops if o["kind"] in ("ARTIFACT", "VERIFY")]
                  == (["ARTIFACT", "VERIFY"] if terminal else []), "long PATR terminal")
            if "decision" in p:
                check(level and stop != LONG_LIMIT and waits[-1] == stop
                      and [o["command"] for o in scored] == checks.stage("ruff")
                      and (p.get("terminal") == "pruned") == terminal, "long PATR scoring")
                active.append(p)
            else:
                check(not scored and "score" not in p and p.get("terminal") != "pruned"
                      and (terminal or level == 0), "long PATR missing decision")
        if level == 0:
            parents = [paths[0]["id"]] * 4 if paths[0]["save"] else []
        else:
            counts = select_long([sum(p["score"]) for p in active])
            parents = []
            for p, n in zip(active, counts):
                check(p["decision"] == ("expand" if n else "prune"), "long PATR ranking")
                parents.extend([p["id"]] * n)
        start = stop
    check(not parents, "unfinished long PATR")


def audit_cache(graph):
    initial = graph["input"]["input_digest"]
    entries, held = {}, {}
    state = initial
    last_batch = -1
    for wave in graph["waves"]:
        if "batch" in wave:
            check(
                wave["batch"] == last_batch + 1
                and len(wave["paths"]) == graph["batches"][wave["batch"]],
                "wrong cache batch",
            )
            last_batch = wave["batch"]
        for path in wave["paths"]:
            if "cache_key" in path:
                tools = [op for op in path["ops"] if op["kind"] == "TOOL"]
                check(len(tools) == 1 and path["save"], "cache candidate")
                (op,) = tools
                key = path["cache_key"]
                if "feedback" in op:
                    check(key == identity([state, op["command"], op["feedback"]]), "invalid cache key")
                check(op["command"] == graph["opening"][len(entries)], "non-guided prefix")
                entries[state, (op["command"],)] = key
                held[key] = path["id"], path["observed_cost_ns"]
                state = key
                if len(held) > graph["cache"]["slots"]:
                    victim = min(held, key=lambda v: held[v][1])
                    check(
                        path["evicted"] == held.pop(victim)[0] and path["evicted"] in wave["release"],
                        "observed cost policy changed",
                    )
            elif "cached_turns" in path:
                cursor, ancestor, missing = initial, None, []
                for i, turn in enumerate(path["cached_turns"]):
                    cmds = tuple(x[1] for x in turn["commands"])
                    hit = entries.get((cursor, cmds))
                    check(
                        cursor == turn["state"] and hit == turn["hit"] and turn["ns"] >= 0,
                        "false cache hit",
                    )
                    if not hit:
                        check(i + 1 == len(path["cached_turns"]), "hit after miss")
                        break
                    cursor = hit
                    if hit in held:
                        ancestor, missing = held[hit][0], []
                    else:
                        missing.append(hit)
                check(
                    ancestor == path["parent"]
                    and missing == [o["recompute"] for o in path["ops"] if "recompute" in o],
                    "invalid cached ancestor or missing re-execution",
                )
    check(last_batch == len(graph["batches"]) - 1, "missing cache batch")


def audit_policy(graph):
    task = graph.get("task")
    if graph.get("strategy") == "rollout-single":
        from evaluation.workloads.common.graphs.suffix import audit
        return audit(graph)
    if str(graph.get("strategy", "")).startswith("rollout-"):
        from evaluation.workloads.common.sampling.rollout import audit
        return audit(graph)
    if graph.get("strategy") == "delivery":
        from evaluation.workloads.tasks.c4.c4_delivery import audit
        return audit(graph)
    if graph.get("strategy") == "offline-smoke":
        from evaluation.workloads.tasks.maven.maven_smoke import audit
        return audit(graph)
    if str(graph.get("strategy", "")).startswith("branch-"):
        from evaluation.archive.workloads.branching import audit
        return audit(graph)
    if graph.get("origin") == "epcc-tools" or str(graph.get("strategy", "")).startswith("agent-"):
        from evaluation.archive.workloads.agent import audit
        return audit(graph)
    if graph.get("strategy") in EXPLORE_STRATEGIES or (task in EXPLORE_TASKS and task not in LEGACY_CONTROLLED):
        from evaluation.archive.workloads.explore import audit
        return audit(graph)
    if graph.get("task") == "django" and graph.get("origin") == "offline":
        from evaluation.workloads.tasks.django.legacy import audit
        return audit(graph)
    if graph.get("task") == "ruff" and graph.get("origin") == "offline-bpo":
        from evaluation.workloads.tasks.ruff.legacy import audit
        return audit(graph)
    if task in LEGACY_CONTROLLED:
        from evaluation.archive.workloads.record import audit
        return audit(graph)
    if graph.get("task") == "xarray":
        from evaluation.workloads.tasks.xarray.legacy import audit
        # Imported segment cache and four-way selection are reconstructed from
        # all seven original routes, rather than the online sampler's two-way rule.
        return audit(graph)
    if graph.get("strategy") == "tvcache":
        audit_cache(graph)
    if graph.get("strategy") == "patr-long":
        audit_long(graph)
    if graph.get("strategy") in ("patr", "patr-long"):
        children = Counter(p["parent"] for w in graph["waves"] for p in w["paths"])
        for wave in graph["waves"]:
            for p in wave["paths"]:
                if "decision" in p:
                    n = ("prune", "continue", "expand").index(p["decision"])
                    check(children[p["id"]] == n and bool(p["save"]) == bool(n), "wrong PATR children")
                    check(
                        p["score"]
                        == [
                            int((o["status"] if "status" in o else o["feedback"]["exit_code"]) == 0)
                            for o in p["ops"]
                            if o["kind"] == "SCORE"
                        ],
                        "incorrect PATR score",
                    )
