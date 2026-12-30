"""Measure exact TVCache prefixes before selecting a system replay input."""
import argparse
from collections import Counter, defaultdict
from itertools import combinations
import json
from pathlib import Path

from evaluation.workloads.runner.events import check


def measure(waves):
    """Use canonical folded waves. Count logical pairs even across separate roots."""
    roots = waves[0]["paths"]
    traces = sorted(t for root in roots for t in root["traces"])
    shared = dict.fromkeys(combinations(traces, 2), 0)
    depth = {None: 0}
    children = defaultdict(list)
    for wave in waves:
        for node in wave["paths"]:
            parent, name = node["parent"], node["id"]
            depth[name] = depth[parent] + sum(op["kind"] == "TOOL" for op in node["ops"])
            for pair in combinations(sorted(node["traces"]), 2):
                shared[pair] = depth[name]
            if parent is not None and node["ops"][0]["kind"] == "TOOL":
                children[parent].append(node)

    forks, visits = [], Counter()
    for parent, branches in children.items():
        if depth[parent] and len({b["ops"][0]["command"] for b in branches}) >= 2:
            forks.append(depth[parent])
            visits.update(t for b in branches for t in b["traces"])
    nested = any(count >= 2 for count in visits.values())
    return dict(roots=len(roots), traces=len(traces), covered=len(visits), nested=nested,
                fork_depths=sorted(forks), pairs_by_depth=dict(sorted(Counter(shared.values()).items())),
                meets_target=len(set(forks)) >= 3 and nested and 2 * len(visits) >= len(traces))


def report(natural, controlled=None):
    """Compare only a derivative of this exact natural graph. Approval is separate."""
    check(natural.get("strategy") == "rollout-tvcache" and natural.get("digests_only")
          and natural.get("layout") == "offline" and "control" not in natural,
          "expected a frozen natural TVCache graph")
    before = measure(natural["waves"])
    result = dict(task=natural["task"], natural=dict(digest=natural["digest"], **before))
    if controlled is not None:
        check(controlled.get("control", {}).get("base_digest") == natural["digest"]
              and all(controlled[k] == natural[k] for k in ("strategy", "task", "input", "layout",
                                                            "digests_only", "registration_digest")),
              "controlled graph is not derived from this TVCache input")
        result["controlled"] = dict(digest=controlled["digest"], **measure(controlled["waves"]))
    return result


def main():
    from evaluation.workloads.runner.run import read_graph

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("natural", type=Path)
    parser.add_argument("controlled", type=Path, nargs="?")
    args = parser.parse_args()
    print(json.dumps(report(read_graph(args.natural), read_graph(args.controlled) if args.controlled else None),
                     indent=2))


if __name__ == "__main__":
    main()
