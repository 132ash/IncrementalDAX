"""Export replay operations and expected digests. Keep raw outputs in private receipts."""

import argparse
import copy
import json
from pathlib import Path

from evaluation.workloads.runner.events import canonical, check

from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.inputs import workload


def portable(graph):
    validate(graph)
    frozen = copy.deepcopy(graph)
    frozen["sample_digest"] = graph["digest"]
    frozen["digests_only"] = True
    for wave in frozen["waves"]:
        for path in wave["paths"]:
            for hit in path.get("cached_turns", ()):
                hit.pop("response", None)
                hit["commands"] = [[None, cmd] for _, cmd in hit["commands"]]
            for op in path["ops"]:
                for key in ("response", "call_id"):
                    op.pop(key, None)
                if "feedback" in op:
                    op["status"] = op.pop("feedback")["exit_code"]
    if frozen["strategy"] == "branch-tvcache":
        from .trie import fold
        check(frozen["layout"] == "independent", "expected eight original trajectories")
        frozen["waves"] = fold(frozen["waves"][0]["paths"])
        frozen["layout"] = "offline"
    frozen["digest"] = graph_id(frozen)
    validate(frozen)
    return frozen


def export(source, target):
    from evaluation.workloads.model_client import assert_no_secrets

    graph = portable(json.loads(source.read_bytes()))
    check(graph["input"] == workload(graph["task"]), "unknown workload")
    assert_no_secrets(graph)
    target.mkdir(parents=True, exist_ok=True)
    name = graph["task"] + "-" + graph["strategy"]
    # An existing shared input must be identical. Never replace a frozen graph.
    spec = target / (graph["task"] + ".input.json")
    if spec.exists():
        check(json.loads(spec.read_bytes()) == graph["input"], "different frozen input")
    else:
        with spec.open("x") as stream:
            json.dump(graph["input"], stream, indent=2)
            stream.write("\n")
    with (target / (name + ".json")).open("xb") as stream:
        stream.write(canonical(graph) + b"\n")
    print(name, graph["digest"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    export(args.source, args.target)
