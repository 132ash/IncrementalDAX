"""Audit the sampled policy without asking a model or changing a replay."""

from collections import Counter

from evaluation.workloads.runner.events import check, identity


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
    if graph.get("strategy") == "tvcache":
        audit_cache(graph)
    if graph.get("strategy") == "patr":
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
