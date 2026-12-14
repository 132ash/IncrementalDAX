"""Campaign-scoped topologies; public and legacy construction stays independent."""
from __future__ import annotations

import copy
from collections import defaultdict

from common import file_sha, inside, read_json, read_jsonl, write_json
from deepseek_client import assert_no_secrets


def campaigns(task):
    groups = defaultdict(list)
    for source in read_json(task / "provenance.json")["trajectories"]:
        if source["split"] == "live_llm":
            groups[source["sampling_params"]["campaign_id"]].append(source)
    return dict(groups)


def search_tree(task_id, entries, traces, kind):
    """Use recorded ancestry, not an LPM trie, to preserve distinct search events."""
    from build_topologies import node, topology
    by_id = {p["rollout_id"]: p for p in entries}
    nodes, paths, visiting = [], {}, set()
    def add(rid):
        if rid in paths:
            return
        if rid in visiting:
            raise ValueError("cycle in live rollout ancestry")
        visiting.add(rid)
        params = by_id[rid]["sampling_params"]
        parent = params["parent_rollout_id"]
        prefix = []
        if parent in by_id:
            add(parent)
            prefix = list(paths[parent])
        elif params["branch_step"]:
            raise ValueError("live parent rollout is missing")
        start = params["branch_step"] + 1
        paths[rid] = prefix
        for nid in prefix:
            item = next(n for n in nodes if n["node_id"] == nid)
            item["source_refs"].append({"rollout_id": rid, "step_range": list(item["step_range"])})
        if start <= len(traces[rid]):
            nid = f"n{len(nodes):04d}"
            item = node(nid, prefix[-1] if prefix else None, rid, start, len(traces[rid]))
            item.update(generation_depth=params["generation_depth"], pruned=params["pruned_at_step"] is not None,
                        pruned_at_step=params["pruned_at_step"], verifier_score=params["verifier_score"],
                        validated=bool(params["checkpoint_image_digest"]), backtracked=params["backtracked"])
            if params["checkpoint_image_digest"]:
                item.update(is_checkpoint=True, checkpoint_image_digest=params["checkpoint_image_digest"])
            nodes.append(item)
            paths[rid].append(nid)
        visiting.remove(rid)
    for rid in sorted(by_id):
        add(rid)
    for item in nodes:
        item["source_refs"].sort(key=lambda ref: ref["rollout_id"])
    extra = {}
    if kind == "bpo_tree":
        extra["branch_points"] = sorted({n["parent_id"] for n in nodes if n["parent_id"]})
    return topology(kind, task_id, nodes, paths, traces, **extra)


def verified_setup(task, entries, traces):
    from build_topologies import setup_topology
    # A checkpoint-only parent is provenance, not a completed GRPO continuation.
    parents = {p["sampling_params"]["parent_rollout_id"] for p in entries}
    leaves = {rid: steps for rid, steps in traces.items() if rid not in parents}
    validator = read_json(task / "validator.json")
    evidence = []
    for e in validator.get("setup_evidence", []):
        if e["rollout_id"] not in leaves:
            continue
        receipt = inside(task, e["receipt_ref"])
        if not receipt.exists() or file_sha(receipt) != e["receipt_sha256"]:
            raise ValueError("setup receipt missing or hash differs")
        data = read_json(receipt)
        p = next(p for p in entries if p["rollout_id"] == e["rollout_id"])["sampling_params"]
        checks = {c["path"]: c for c in data["checks"]}
        if (data["rollout_id"] != e["rollout_id"] or data["step"] != e["step"] or
                data["task_id"] != task.name or data.get("campaign_id") != p["campaign_id"] or
                not p["hot_paths"] or not all(c in checks and checks[c]["exists"] is True and
                checks[c]["size_bytes"] > 0 for c in p["hot_paths"])):
            raise ValueError("invalid setup runtime receipt")
        evidence.append(e)
    return setup_topology(task.name, leaves, {"setup_evidence": evidence})


def expected_live_topologies(task, campaign=None):
    from build_topologies import cold, trie
    outputs = {}
    for cid, entries in sorted(campaigns(task).items()):
        if campaign is not None and cid != campaign:
            continue
        traces = {p["rollout_id"]: read_jsonl(inside(task, p["normalized_path"])) for p in entries}
        tree = trie(task.name, traces)
        values = {"grpo_cold.json": cold(task.name, traces), "tvcache_trie.json": tree}
        params = entries[0]["sampling_params"]
        if any(p["sampling_params"]["branch_step"] for p in entries):
            values["bpo_tree.json"] = search_tree(task.name, entries, traces, "bpo_tree")
        elif params["sampling_mode"] == "independent" and tree["stats"]["branching_nodes"]:
            values["bpo_tree.json"] = copy.deepcopy(tree)
            values["bpo_tree.json"]["topology_kind"] = "bpo_tree"
        if params["sampling_mode"] == "beam_mcts":
            values["mcts_tree.json"] = search_tree(task.name, entries, traces, "mcts_tree")
        setup = verified_setup(task, entries, traces)
        if setup:
            values["grpo_setup.json"] = setup
        for value in values.values():
            value["campaign_id"] = cid
        observed = [p["sampling_params"]["verifier_passed"] for p in entries if p["sampling_params"]["verifier_passed"] is not None]
        values["campaign.json"] = {"schema_version": "1.0", "task_id": task.name, "campaign_id": cid,
            "model_name": entries[0]["model_name"], **{k: params[k] for k in (
                "sampling_mode", "thinking", "reasoning_effort", "system_prompt_sha256", "task_prompt_sha256",
                "tool_schema_sha256", "container_image_digest", "config_sha256")},
            "trajectory_count": len(entries), "prefix_reuse_ratio": tree["stats"]["prefix_reuse_ratio"],
            "verifier_pass_rate": sum(observed) / len(observed) if observed else None,
            "verified_rollout_count": len(observed), "source_rollouts": sorted(traces)}
        outputs[cid] = values
    return outputs


def build_live_task(task, campaign=None):
    outputs = expected_live_topologies(task, campaign)
    for cid, values in outputs.items():
        directory = inside(task, "topologies/live/" + cid)
        for name in ("campaign", "grpo_cold", "tvcache_trie", "bpo_tree", "grpo_setup", "mcts_tree"):
            path = directory / (name + ".json")
            if path.exists() and path.name not in values:
                path.unlink()
        for name, value in values.items():
            assert_no_secrets(value)
            write_json(directory / name, value)
    return outputs


def live_summary(task):
    return [values["campaign.json"] for values in expected_live_topologies(task).values()]


def update_live_summary(task):
    summaries = live_summary(task)
    if not summaries:
        return
    manifest = read_json(task / "manifest.json")
    manifest.update(live_trajectory_count=sum(s["trajectory_count"] for s in summaries), live_campaigns=summaries)
    write_json(task / "manifest.json", manifest)
