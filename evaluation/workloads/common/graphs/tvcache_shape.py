"""Measure exact TVCache prefixes before selecting a system replay input."""
import argparse
from collections import Counter, defaultdict
from itertools import combinations
import json
from pathlib import Path
import re

from evaluation.workloads.runner.events import check


def _action(op, *, early=False):
    """Screen obvious padding. The task audit still has to verify the two effects."""
    if not early and op.get("role") != "attempt":
        return None
    command, _, script = op["command"].strip().partition("<<")
    actions = []
    for step in re.split(r"[\n;&|()]+", command):
        step = re.sub(r"\s+#.*", "", step)
        words = step.strip().split()
        if not words or words[0].startswith("#"):
            continue
        if words[0] in (":", "true", "false", "sleep", "exit", "set"):
            continue
        if words[0] in ("echo", "printf") and ">" not in step and "$" not in step:
            continue
        if not early:
            if words[0] in ("cd", "export", "pwd", "ls", "date", "which", "env", "uname", "mkdir"):
                continue
            if words[0] in ("cat", "head", "tail", "wc", "stat", "du", "find") and ">" not in step:
                continue
            if words[1:] in (["-V"], ["-version"], ["--version"]):
                continue
        actions.append(tuple(words))
    return (tuple(actions), script) if actions else None


def _starts_execution(task, op):
    """Even a failed first invocation ends the pre-execution window."""
    if task == "maven":
        from evaluation.workloads.tasks.maven.frontier import event_for
        return event_for(op) in ("build", "build-ok", "runtime")
    if task == "c4":
        if "c4_frontier" in op:
            return op["c4_frontier"]["pack"] != "none"
        # Script text in a here-document does not execute the packer.
        command = op["command"].replace("\\\n", " ").split("<<", 1)[0]
        return bool(re.search(
            r"""(?:^|[;&|(])\s*(?:\S*/)?python3?\s+['"]?(?:/app/|\./)?compress\.py['"]?\s+"""
            r"""['"]?/app/c4_sample/?['"]?\s+[^\s;&|]+""", command, re.M))
    return bool(_action(op))


def _successful_execution(task, op):
    if task == "c4" and "c4_frontier" in op:
        from evaluation.workloads.tasks.c4.frontier import event_for
        return event_for(op) == "P0"
    return op.get("status") == 0 and bool(_action(op))


def _witnesses(branches, totals, cut, *, early):
    """Each of two distinct immediate actions needs its own qualifying path."""
    actions, eligible = set(), []
    for branch in branches:
        action = _action(branch["ops"][0], early=early)
        if early:
            qualifying = [t for t in branch["traces"] if 3 * cut <= totals[t]]
        else:
            qualifying = [t for t in branch["traces"] if 2 * cut >= totals[t]]
        if action and qualifying:
            actions.add(action)
            eligible.append(dict(node=branch["id"], traces=qualifying))
    return eligible if len(actions) >= 2 else []


def measure(waves, *, task=None):
    """Use canonical folded waves. Count logical pairs even across separate roots."""
    roots = waves[0]["paths"]
    traces = sorted(t for root in roots for t in root["traces"])
    shared = dict.fromkeys(combinations(traces, 2), 0)
    depth = {None: 0}
    started = {None: False}
    execution = {None: None}
    totals = {}
    children = defaultdict(list)
    for wave in waves:
        for node in wave["paths"]:
            parent, name = node["parent"], node["id"]
            tools = [op for op in node["ops"] if op["kind"] == "TOOL"]
            depth[name] = depth[parent] + len(tools)
            totals.update(dict.fromkeys(node["traces"], depth[name]))
            started[name] = started[parent]
            execution[name] = execution[parent]
            if len(node["traces"]) > 1 and execution[name] is None:
                for i, op in enumerate(tools, depth[parent] + 1):
                    if _starts_execution(task, op):
                        started[name] = True
                        if _successful_execution(task, op):
                            execution[name] = i
                            break
            for pair in combinations(sorted(node["traces"]), 2):
                shared[pair] = depth[name]
            if parent is not None and node["ops"][0]["kind"] == "TOOL":
                children[parent].append(node)

    forks, early_forks, deep_forks, visits = [], [], [], Counter()
    for parent, branches in children.items():
        cut = depth[parent]
        if not cut or len({b["ops"][0]["command"] for b in branches}) < 2:
            continue
        forks.append(cut)
        visits.update(t for b in branches for t in b["traces"])
        if not started[parent]:
            eligible = _witnesses(branches, totals, cut, early=True)
            if eligible:
                early_forks.append(dict(node=parent, depth=cut, branches=eligible))
        elif execution[parent] is not None:
            eligible = _witnesses(branches, totals, cut, early=False)
            if eligible:
                deep_forks.append(dict(node=parent, depth=cut, execution_depth=execution[parent],
                                       branches=eligible))
    nested = any(count >= 2 for count in visits.values())
    return dict(roots=len(roots), traces=len(traces), covered=len(visits), nested=nested,
                fork_depths=sorted(forks), pairs_by_depth=dict(sorted(Counter(shared.values()).items())),
                tools_by_trace=totals, early_forks=early_forks, deep_forks=deep_forks,
                meets_target=len(set(forks)) >= 3 and nested and 2 * len(visits) >= len(traces)
                and bool(early_forks) and bool(deep_forks))


def report(natural, controlled=None):
    """Inspect a shared batch, or a historical natural graph and its derivative."""
    from evaluation.workloads.common.sampling.flash import DESIGNED, FOUR_WAY

    check(natural.get("strategy") == "rollout-tvcache" and natural.get("digests_only")
          and natural.get("layout") == "offline" and "control" not in natural,
          "expected a frozen TVCache graph")
    if natural.get("schedule") in FOUR_WAY:
        from evaluation.workloads.common.graphs import shared_tree

        sources = natural["sources"]
        check(controlled is None and len(sources) == 4, "expected one four-source shared graph")
        paths = shared_tree.expand(natural["waves"])
        pool = {name: dict(id=name, ops=p["ops"]) for name, p in zip(sources, paths, strict=True)}
        if natural["schedule"] == DESIGNED:
            from evaluation.workloads.common.sampling.design import tree
            result = tree(natural["design"]["t" + str(len(natural["requests"]))], pool)
        else:
            result = shared_tree.plan(list(pool.values()), task=natural["task"])
        check(result["sources"] == sources and result["waves"] == natural["waves"], "invalid shared TVCache tree")
        return dict(task=natural["task"], shared=dict(digest=natural["digest"], sources=sources,
                                                   supplements=len(natural["requests"]), **result["shape"]))
    before = measure(natural["waves"], task=natural["task"])
    result = dict(task=natural["task"], natural=dict(digest=natural["digest"], **before))
    if controlled is not None:
        check(controlled.get("control", {}).get("base_digest") == natural["digest"]
              and all(controlled[k] == natural[k] for k in ("strategy", "task", "input", "layout",
                                                            "digests_only", "registration_digest")),
              "controlled graph is not derived from this TVCache input")
        after = measure(controlled["waves"], task=natural["task"])
        check(before["tools_by_trace"].keys() == after["tools_by_trace"].keys()
              and before["traces"] == after["traces"], "changed logical TVCache paths")
        result["controlled"] = dict(digest=controlled["digest"], **after)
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
