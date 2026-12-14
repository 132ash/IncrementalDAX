#!/usr/bin/env python3
"""Build deterministic prefix topologies without inserting, cloning or editing actions."""
from __future__ import annotations

import copy
import re
from collections import Counter

from common import (action_key, public_entries, read_json, read_jsonl, refresh_registry,
                    task_dirs, task_parser, write_json)


def stats(nodes, paths, traces):
    children = Counter(n["parent_id"] for n in nodes if n["parent_id"] is not None)
    unique = sum(n["step_range"][1] - n["step_range"][0] + 1 for n in nodes)
    total = sum(map(len, traces.values()))
    shared = [n["step_range"][1] for n in nodes if len(n["source_refs"]) >= 2]
    return dict(total_steps=total, unique_steps=unique,
                prefix_reuse_ratio=1 - unique / total if total else 0,
                unique_step_ratio=unique / total if total else 0,
                max_depth=max(map(len, traces.values()), default=0),
                max_fanout=max([sum(n["parent_id"] is None for n in nodes), *children.values()], default=0),
                max_shared_prefix_depth=max(shared, default=0),
                branching_nodes=sum(v >= 2 for v in children.values()), trajectory_count=len(paths))


def node(node_id, parent, rollout, start, end, refs=None):
    return dict(node_id=node_id, parent_id=parent, rollout_id=rollout, step_range=[start, end],
                is_checkpoint=False, is_setup_boundary=False, source_provenance_id=rollout,
                source_refs=refs or [dict(rollout_id=rollout, step_range=[start, end])])


def topology(kind, task_id, nodes, paths, traces, **extra):
    return dict(schema_version="1.0", topology_kind=kind, task_id=task_id,
                source_rollouts=sorted(traces), nodes=nodes, paths=paths,
                stats=stats(nodes, paths, traces), **extra)


def cold(task_id, traces, kind="grpo_cold"):
    nodes, paths = [], {}
    for rid, steps in sorted(traces.items()):
        identifier = f"n{len(nodes):04d}"
        nodes.append(node(identifier, None, rid, 1, len(steps)))
        paths[rid] = [identifier]
    return topology(kind, task_id, nodes, paths, traces)


def trie(task_id, traces):
    root = dict(children={}, members=[], depth=0, terminal=False)
    for rid, steps in sorted(traces.items()):
        current = root
        for depth, step in enumerate(steps, 1):
            key = action_key(step)
            current = current["children"].setdefault(key, dict(children={}, members=[], depth=depth, terminal=False))
            current["members"].append(rid)
        current["terminal"] = True
    nodes, paths = [], {rid: [] for rid in sorted(traces)}
    # Compress only nonbranching, nonterminal edges. Shared prefixes retain all
    # source ranges; source-specific original command strings remain in JSONL.
    pending = [(child, None) for child in reversed(list(root["children"].values()))]
    while pending:
        current, parent = pending.pop()
        start = current["depth"]
        while len(current["children"]) == 1 and not current["terminal"]:
            current = next(iter(current["children"].values()))
        members = sorted(current["members"])
        identifier = f"n{len(nodes):04d}"
        refs = [dict(rollout_id=rid, step_range=[start, current["depth"]]) for rid in members]
        nodes.append(node(identifier, parent, members[0], start, current["depth"], refs))
        for rid in members:
            paths[rid].append(identifier)
        pending.extend((child, identifier) for child in reversed(list(current["children"].values())))
    return topology("tvcache_trie", task_id, nodes, paths, traces)


def setup_topology(task_id, traces, validator):
    evidence = validator.get("setup_evidence", [])
    # Evidence must be tied to each exact rollout and to a validator receipt.
    # There is no heuristic fallback from ASB stage numbers or shell keywords.
    verified = {e["rollout_id"]: e for e in evidence
                if e.get("validated") is True and e["rollout_id"] in traces}
    if set(verified) != set(traces) or len(traces) < 2:
        return None
    points = {e["step"] for e in verified.values()}
    if len(points) != 1:
        return None
    boundary = next(iter(points))
    if boundary < 1 or any(boundary >= len(s) for s in traces.values()):
        return None
    prefixes = {tuple(action_key(s) for s in steps[:boundary]) for steps in traces.values()}
    if len(prefixes) != 1:
        return None
    first = sorted(traces)[0]
    refs = [dict(rollout_id=rid, step_range=[1, boundary]) for rid in sorted(traces)]
    nodes = [node("n0000", None, first, 1, boundary, refs)]
    nodes[0].update(is_checkpoint=True, is_setup_boundary=True)
    paths = {}
    for rid, steps in sorted(traces.items()):
        identifier = f"n{len(nodes):04d}"
        nodes.append(node(identifier, "n0000", rid, boundary + 1, len(steps)))
        paths[rid] = ["n0000", identifier]
    return topology("grpo_setup", task_id, nodes, paths, traces, setup_checkpoint_step=boundary)


STAGES = [
    ("source_checkout", r"(?:^|[;&|\n]\s*|\s)git\s+clone\b"),
    ("unpack", r"(?:^|[;&|\n]\s*)\s*(?:tar\s+[^\n]*[x]|unzip\s)"),
    ("configure", r"(?:^|[;&|\n]\s*)\s*(?:cmake\s|\./configure\b)"),
    ("build", r"(?:^|[;&|\n]\s*)\s*(?:make\s|ninja\b|cmake\s+--build\b)"),
    ("training", r"(?:^|[;&|\n]\s*|\s)(?:\S*/)?caffe\s+train\b"),
    ("test", r"(?:^|[;&|\n]\s*)\s*(?:pytest\b|ctest\b|python\S*\s+-m\s+pytest\b)"),
]


def milestone_chain(task_id, traces):
    nodes, paths = [], {}
    useful = False
    for rid, steps in sorted(traces.items()):
        cuts = {}
        for index, step in enumerate(steps, 1):
            if step["tool"] != "bash":
                continue
            command = step["command"]
            for label, pattern in STAGES:
                if re.search(pattern, command):
                    cuts[index] = label
                    break
        useful |= len(cuts) >= 2
        cuts.setdefault(len(steps), "trajectory_end")
        start, parent, paths[rid] = 1, None, []
        for end, label in sorted(cuts.items()):
            identifier = f"n{len(nodes):04d}"
            item = node(identifier, parent, rid, start, end)
            item["milestone"] = dict(label=label, basis="recorded_command_boundary",
                                     source_locator=steps[end-1]["source_locator"], validated=False)
            nodes.append(item)
            paths[rid].append(identifier)
            start, parent = end + 1, identifier
    if not useful:
        return None
    return topology("mcts_chain", task_id, nodes, paths, traces,
                    notes=["Chronological phase chains extracted from real actions; no search branches, successful builds or restorable checkpoints are asserted."])


def expected_topologies(task):
    task_id = task.name
    entries = public_entries(task)
    traces = {p["rollout_id"]: read_jsonl(task / p["normalized_path"]) for p in entries}
    outputs = {}
    if len(traces) == 1:
        outputs["single_trace.json"] = cold(task_id, traces, "single_trace")
    elif len(traces) >= 2:
        outputs["grpo_cold.json"] = cold(task_id, traces)
        tree = trie(task_id, traces)
        outputs["tvcache_trie.json"] = tree
        children = Counter(n["parent_id"] for n in tree["nodes"] if n["parent_id"] is not None)
        cuts = sorted(k for k, v in children.items() if v >= 2)
        if cuts:
            bpo = copy.deepcopy(tree)
            bpo.update(topology_kind="bpo_tree", branch_points=cuts)
            # Logical cut candidates, not verified VM snapshot receipts.
            outputs["bpo_tree.json"] = bpo
        setup = setup_topology(task_id, traces, read_json(task / "validator.json"))
        if setup:
            outputs["grpo_setup.json"] = setup
        chain = milestone_chain(task_id, traces)
        if chain:
            outputs["mcts_chain.json"] = chain
    legacy = [p for p in read_json(task / "provenance.json")["trajectories"] if p["split"] == "legacy_exp3"]
    if legacy:
        tree = trie(task_id, {p["rollout_id"]: read_jsonl(task / p["normalized_path"]) for p in legacy})
        tree["topology_kind"] = "legacy_exp3_bpo"
        outputs["legacy_exp3_bpo.json"] = tree
    return outputs


def build_task(task):
    outputs = expected_topologies(task)
    directory = task / "topologies"
    directory.mkdir(exist_ok=True)
    # Remove only generated canonical topologies made obsolete by new evidence.
    for name in ["single_trace", "grpo_cold", "tvcache_trie", "bpo_tree", "grpo_setup", "mcts_chain", "legacy_exp3_bpo"]:
        path = directory / (name + ".json")
        if path.exists() and path.name not in outputs:
            path.unlink()
    for name, value in outputs.items():
        write_json(directory / name, value)
    manifest = read_json(task / "manifest.json")
    manifest["eligible_rollouts"] = sorted(v["topology_kind"] for v in outputs.values() if v["topology_kind"] != "legacy_exp3_bpo")
    choices = ["grpo_setup", "bpo_tree", "tvcache_trie", "grpo_cold", "single_trace"]
    manifest["recommended_primary_rollout"] = next((c for c in choices if c in manifest["eligible_rollouts"]), None)
    manifest["setup_checkpoint_step"] = outputs.get("grpo_setup.json", {}).get("setup_checkpoint_step")
    if manifest["setup_checkpoint_step"] is not None:
        manifest["setup_status"] = "validated"
    elif manifest["setup_status"] == "validated":
        manifest["setup_status"] = "pending_runtime_evidence"
    write_json(task / "manifest.json", manifest)
    return sorted(outputs)


if __name__ == "__main__":
    parser = task_parser(__doc__)
    parser.add_argument("--split", choices=["public_multi", "live_llm", "all"], default="all")
    parser.add_argument("--campaign")
    args = parser.parse_args()
    for task in task_dirs(args):
        if args.split in {"public_multi", "all"}:
            print(task.name, ", ".join(build_task(task)) or "no public trajectory available")
        if args.split in {"live_llm", "all"}:
            from live_topologies import build_live_task, update_live_summary
            for campaign, outputs in build_live_task(task, args.campaign).items():
                print(task.name, campaign, ", ".join(outputs))
            update_live_summary(task)
    if args.split in {"public_multi", "all"}:
        refresh_registry(args.root)
