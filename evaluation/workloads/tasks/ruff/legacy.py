"""Offline TVCache schedule for the recorded Ruff build and E251 reproduction."""
import json

from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.policy import GRAPHS

BPO = "05bb29888d5825eccbdfd511f844000529f9b7981de971f576e979fc3884b650"


def derive():
    """Use the first continuation of trunk2 and all three direct siblings of trunk2."""
    source = json.loads((GRAPHS / "ruff-bpo.json").read_bytes())
    check(source.pop("digest") == BPO == identity(source), "changed Ruff BPO reference")
    paths = {p["id"]: p for w in source["waves"] for p in w["paths"]}
    build, repro = paths["trunk1"], paths["trunk2"]
    # The BPO stage probes build additional test binaries. Keep them private
    # to the one route that actually ran them, after saving the common state.
    probes = repro["ops"][2:]
    repro["ops"] = repro["ops"][:2]
    repro.pop("score")
    check([op["kind"] for op in probes] == ["SCORE"] * 3, "unexpected stage probes")
    state = source["input"]["input_digest"]
    cache = []
    for path, command in zip((build, repro), source["opening"], strict=True):
        wait, op = path["ops"]
        check(wait["kind"] == "WAIT" and op["kind"] == "TOOL" and op["command"] == command,
              "Ruff prefix mismatch")
        key = identity([state, command, op["expected"]])
        path["cache_key"] = key
        cache.append(dict(state=state, commands=[[None, command]], hit=key))
        state = key
    repro["evicted"] = build["id"]
    waves = [dict(paths=[build], release=[]), dict(paths=[repro], release=[build["id"]])]
    owner = paths["trunk2-s0"]
    owner.update(ops=probes + owner["ops"], cached_turns=[])
    batches = [(owner, paths["trunk1-s0"]), (paths["trunk1-s1"], paths["trunk1-s2"])]
    for i, batch in enumerate(batches):
        for path in batch:
            if path is owner:
                continue
            wait, op = path["ops"][:2]
            check(path["parent"] == build["id"] and wait["kind"] == "WAIT" and op == repro["ops"][1],
                  "unmatched Ruff reproduction or feedback")
            # Turn one was inherited in the source, with no separate request.
            # Only the second cache hit consumes this route's own recorded wait.
            hits = [dict(cache[0], ns=0), dict(cache[1], ns=wait["ns"], request_id=wait["request_id"])]
            path.update(parent=repro["id"], ops=path["ops"][2:], cached_turns=hits)
        release = [repro["id"]] if i == len(batches) - 1 else []
        waves.append(dict(batch=i, paths=list(batch), release=release))
    graph = dict(schema=1, task="ruff", strategy="tvcache", origin="offline-bpo", source_digest=BPO,
                 input=source["input"], opening=source["opening"], turn_limit=source["turn_limit"],
                 cache=dict(slots=1, policy="longest recorded prefix"), capacity=2, batches=[2, 2],
                 waves=waves, digests_only=True)
    return dict(graph, digest=identity(graph))


def audit(graph):
    check(graph == derive(), "changed Ruff TVCache schedule or observations")
