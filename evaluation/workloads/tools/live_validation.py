"""Offline live-sampling provenance, anti-tampering and deterministic replay gates."""
from __future__ import annotations

from pathlib import Path

from common import action_key, check_size, file_sha, inside, json_bytes, read_json, sha256
from deepseek_client import BASH_TOOL, assert_no_secrets, endpoint_uri
from live_config import RUNTIME_KEYS, digest_json, policy_revision
from live_records import normalized_bytes, parse_live_raw
from live_topologies import campaigns, expected_live_topologies, live_summary


def validate_live(task, root, traces, *, raw_cache=None, verify_raw=False):
    from validate_workloads import require, schema_check, validate_topology
    groups = campaigns(task)
    if not groups:
        require(not any((task / "topologies/live").glob("*/*.json")), "orphan live topology")
        return
    all_sources = {p["rollout_id"]: p for entries in groups.values() for p in entries}
    expected_timing = {inside(task, p["sampling_params"]["timing_sidecar_path"]) for p in all_sources.values()}
    require(set((task / "trajectories/live_timing").glob("*.json")) == expected_timing, "orphan or missing timing sidecar")
    parsed, raw_records = {}, {}
    for cid, entries in groups.items():
        policies = set()
        for source in entries:
            rid, params = source["rollout_id"], source["sampling_params"]
            steps = traces[rid]
            require(rid.startswith(f"live__{cid}__"), "live rollout ID/campaign mismatch")
            require(source["repo_id"] == "live_llm/" + cid, "live repository identity mismatch")
            expected_source = f"{task.name}/{cid}/{rid}.raw.json"
            require(source["source_path"] == expected_source and source["raw_cache_key"] == "live_sampling/" + expected_source,
                    "live raw cache identity mismatch")
            require(endpoint_uri(source["source_url"]) == source["source_url"], "noncanonical live endpoint")
            policies.add((source["model_name"], source["revision"], *(params[k] for k in (
                "thinking", "reasoning_effort", "actual_model", "system_prompt_sha256", "task_prompt_sha256",
                "tool_schema_sha256", "container_image_digest", "network_isolated", "sampling_mode", "config_sha256"))))
            contract = {"image_digest": params["container_image_digest"],
                        **{k: params[k] for k in ("system_prompt_sha256", "task_prompt_sha256", "tool_schema_sha256")}}
            config = {"model": source["model_name"], "mode": params["sampling_mode"],
                      "thinking": params["thinking"], "reasoning_effort": params["reasoning_effort"]}
            require(policy_revision(contract, config) == source["revision"], "live policy revision differs")
            require(params["tool_schema_sha256"] == digest_json(BASH_TOOL), "live tool contract changed")
            seen = set()
            for step in steps:
                require(step["tool"] == "bash" and isinstance(step["cwd"], str) and step["cwd"].startswith("/") and
                        type(step["expected_exit_code"]) is int and step["token_source"] == "exact",
                        "live actions require bash, absolute cwd, real exit codes and exact tokens")
                ti = step["source_turn_index"]
                if ti in seen:
                    require(step["output_tokens"] == 0 and step["token_basis"] == "shared_turn_already_counted",
                            "multiple tool calls charged twice")
                else:
                    require(step["token_basis"] == "assistant_turn_once", "missing assistant turn token accounting")
                seen.add(ti)
            tp = inside(task, params["timing_sidecar_path"])
            require(tp == task.resolve() / f"trajectories/live_timing/{rid}.timing.json", "unexpected timing path")
            require(tp.is_file() and file_sha(tp) == params["timing_sidecar_sha256"], "timing sidecar missing or hash differs")
            timing = read_json(tp)
            schema_check(root, "timing_sidecar", timing)
            require((timing["task_id"], timing["campaign_id"], timing["rollout_id"]) == (task.name, cid, rid),
                    "timing sidecar identity mismatch")
            require(len(timing["steps"]) == len(steps), "timing step count differs")
            for step, metric in zip(steps, timing["steps"]):
                require(metric["step_id"] == step["step_id"] and metric["completion_tokens"] == step["output_tokens"],
                        "timing/actions token or step identity mismatch")
                if step["token_basis"] == "shared_turn_already_counted":
                    require(metric["api_latency_ms"] == metric["estimated_cost_usd"] == metric["prompt_tokens"] == 0,
                            "shared turn timing or cost counted twice")
                if metric["reasoning_tokens"] is not None:
                    require(metric["reasoning_tokens"] <= metric["completion_tokens"], "invalid reasoning token count")
            parent_id = params["parent_rollout_id"]
            if parent_id:
                require(parent_id in all_sources and parent_id != rid, "missing or self-referencing live parent")
                parent = all_sources[parent_id]["sampling_params"]
                require(parent["campaign_id"] == cid, "cross-campaign parent")
                branch = params["branch_step"]
                require(branch == len(traces[parent_id]) and branch <= len(steps), "invalid live branch boundary")
                require([action_key(s) for s in steps[:branch]] == [action_key(s) for s in traces[parent_id]],
                        "fabricated parent/child shared prefix")
                require(steps[:branch] == traces[parent_id], "inherited prefix metrics or command bytes differ")
                require(params["initial_messages_sha256"] == parent["final_messages_sha256"],
                        "child prompt/history differs from its parent checkpoint")
                require(params["parent_checkpoint_image_digest"] is not None and
                        params["parent_checkpoint_image_digest"] == parent["checkpoint_image_digest"],
                        "child does not use its parent's checkpoint image")
                require(params["generation_depth"] > parent["generation_depth"], "invalid search generation ancestry")
            else:
                require(params["branch_step"] == 0 and params["parent_checkpoint_image_digest"] is None,
                        "unparented live branch claims a shared prefix")
            require(params["pruned_at_step"] is None or (params["status"] == "pruned" and
                    params["pruned_at_step"] == len(steps)), "invalid prune marker")
            if params["verifier_passed"] is not None:
                require(params["verifier_basis"] == "external_command", "heuristic score must not claim verifier success")
            rawpath = inside(raw_cache or task.parent.parent / ".artifacts", source["raw_cache_key"])
            if verify_raw:
                require(rawpath.is_file(), "live raw transcript missing; supply --live-raw-cache-dir")
            if rawpath.is_file():
                require(file_sha(rawpath) == source["raw_sha256"], "live raw SHA256 mismatch")
                raw = read_json(rawpath)
                reproduced, sidecar = parse_live_raw(raw)
                require(reproduced == steps and sidecar == timing, "live actions/timing cannot be reproduced from raw transcript")
                require(normalized_bytes(reproduced) == inside(task, source["normalized_path"]).read_bytes() and
                        json_bytes(sidecar) == tp.read_bytes(), "live normalized bytes cannot be reproduced from raw transcript")
                require(raw["campaign_id"] == cid and raw["rollout_id"] == rid and raw["contract"]["task_id"] == task.name,
                        "live raw identity differs")
                for name in ("system_prompt", "task_prompt"):
                    require(sha256(raw["contract"][name].encode()) == params[name + "_sha256"], "raw prompt hash differs")
                require(raw["config"]["model"] == source["model_name"] and raw["config"]["mode"] == params["sampling_mode"] and
                        raw["config"]["thinking"] == params["thinking"] and raw["config"]["reasoning_effort"] == params["reasoning_effort"],
                        "raw model/thinking policy differs")
                require(raw["contract"]["image_digest"] == params["container_image_digest"], "raw initial image differs")
                require(digest_json({k: v for k, v in raw["config"].items() if k not in RUNTIME_KEYS}) == params["config_sha256"],
                        "raw config hash differs")
                require(digest_json(raw["initial_messages"]) == params["initial_messages_sha256"] and
                        digest_json(raw["messages"]) == params["final_messages_sha256"], "raw messages hash differs")
                for key in ("parent_rollout_id", "branch_step", "generation_depth", "pruned_at_step", "checkpoint_image_digest",
                            "parent_checkpoint_image_digest", "verifier_score", "verifier_passed", "backtracked"):
                    require(raw[key] == params[key], "raw branching/verifier metadata differs: " + key)
                require({t["response"]["model"] for t in raw["turns"]} == {params["actual_model"]}, "raw API model drift")
                if raw.get("setup"):
                    receipts = [e for e in read_json(task / "validator.json").get("setup_evidence", []) if e["rollout_id"] == rid]
                    require(len(receipts) == 1, "missing live runtime setup evidence")
                    data = read_json(inside(task, receipts[0]["receipt_ref"]))
                    require(data["checks"] == raw["setup"]["checks"] and data["step"] == raw["setup"]["step"] == params["setup_step"],
                            "setup receipt cannot be reproduced from runtime probe")
                parsed[rid], raw_records[rid] = sidecar, raw
            assert_no_secrets(source)
            for path in (inside(task, source["normalized_path"]), tp):
                check_size(path)
                assert_no_secrets(path.read_text())
        require(len(policies) == 1, "mixed model/thinking/prompt/image policies in live campaign")
    for rid, raw in raw_records.items():
        parent = raw["parent_rollout_id"]
        if parent and parent in raw_records:
            require(raw["initial_messages"] == raw_records[parent]["messages"], "child raw history changed")
        elif parent is None:
            require(raw["initial_messages"] == [{"role": "system", "content": raw["contract"]["system_prompt"]},
                {"role": "user", "content": raw["contract"]["task_prompt"]}], "root prompt/history was injected")
    expected = expected_live_topologies(task)
    actual = {p.name for p in (task / "topologies/live").iterdir()} if (task / "topologies/live").exists() else set()
    require(actual == set(expected), "missing or orphan live campaign topology directory")
    for cid, values in expected.items():
        directory = inside(task, "topologies/live/" + cid)
        require({p.name for p in directory.glob("*.json")} == set(values), "missing or unjustified live topology")
        for name, value in values.items():
            path = directory / name
            check_size(path)
            assert_no_secrets(path.read_text())
            require(read_json(path) == value, "live topology is not its deterministic construction")
            if name != "campaign.json":
                schema_check(root, "topology", value)
                validate_topology(value, traces)
    for path in (task / "provenance.json", task / "validator.json", task / "manifest.json"):
        assert_no_secrets(path.read_text())
    for cid in groups:
        for path in (task / "receipts" / cid).rglob("*"):
            if not path.is_file():
                continue
            check_size(path, 4096)
            assert_no_secrets(path.read_text())
    manifest = read_json(task / "manifest.json")
    require(manifest.get("live_trajectory_count") == len(all_sources) and manifest.get("live_campaigns") == live_summary(task),
            "stale live manifest statistics")
