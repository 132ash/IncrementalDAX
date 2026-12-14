#!/usr/bin/env python3
"""Offline schema, source, topology, compatibility and publication-size gate."""
from __future__ import annotations

from pathlib import Path
from functools import lru_cache
from urllib.parse import quote

from common import (MAX_BYTES, PUBLIC_KINDS, REPO, ROOT, action_key, check_size, file_sha, inside,
                    read_json, read_jsonl, sequence_sha, status_for, task_dirs, task_parser)


def require(condition, message):
    if not condition:
        raise ValueError(message)


@lru_cache(maxsize=32)
def schema_validator(root, name):
    try:
        from jsonschema import Draft202012Validator, FormatChecker
    except ImportError as error:
        raise RuntimeError("Install evaluation/workloads/requirements.txt before validation") from error
    schema = read_json(root / "schema" / (name + ".schema.json"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def schema_check(root, name, value):
    validator = schema_validator(root, name)
    errors = sorted(validator.iter_errors(value), key=lambda e: str(e.path))
    if errors:
        error = errors[0]
        raise ValueError(f"{name} schema {list(error.path)}: {error.message}")


def validate_topology(value, traces):
    require(set(value["source_rollouts"]) == set(value["paths"]), "topology rollout/path mismatch")
    require(set(value["source_rollouts"]) <= set(traces), "unknown source rollout")
    nodes = {n["node_id"]: n for n in value["nodes"]}
    require(len(nodes) == len(value["nodes"]), "duplicate node ID")
    used = set()
    for identifier, n in nodes.items():
        rid = n["rollout_id"]
        require(rid in traces and n["source_provenance_id"] == rid, "node has no matching provenance")
        start, end = n["step_range"]
        require(1 <= start <= end <= len(traces[rid]), "node step range outside source")
        keys = [action_key(s) for s in traces[rid][start-1:end]]
        ref_ids = set()
        for ref in n["source_refs"]:
            rr, (a, b) = ref["rollout_id"], ref["step_range"]
            require(rr in traces and 1 <= a <= b <= len(traces[rr]), "source ref range outside source")
            require(keys == [action_key(s) for s in traces[rr][a-1:b]], "fabricated shared prefix / source mismatch")
            require(rr not in ref_ids, "duplicate source ref")
            ref_ids.add(rr)
        require(rid in ref_ids, "canonical source absent from node refs")
        require(n["parent_id"] is None or n["parent_id"] in nodes, "unknown parent")
    for rid, path in value["paths"].items():
        position, previous = 1, None
        require(len(path) == len(set(path)), "cycle in rollout path")
        for identifier in path:
            require(identifier in nodes, "unknown path node")
            n = nodes[identifier]
            require(n["parent_id"] == previous, "path skips or grafts a parent")
            refs = [r for r in n["source_refs"] if r["rollout_id"] == rid]
            require(len(refs) == 1, "path has no exact source ref")
            start, end = refs[0]["step_range"]
            require(start == position, "path omits, repeats, or reorders source actions")
            position, previous = end + 1, identifier
            used.add(identifier)
        require(position == len(traces[rid]) + 1, "path truncates a trajectory")
    require(used == set(nodes), "unreachable topology nodes")
    from build_topologies import stats
    selected = {r: traces[r] for r in value["source_rollouts"]}
    require(value["stats"] == stats(value["nodes"], value["paths"], selected), "topology statistics differ")


def validate_setup(task, manifest, traces):
    validator = read_json(task / "validator.json")
    live = {p["rollout_id"]: p["sampling_params"] for p in read_json(task / "provenance.json")["trajectories"]
            if p["split"] == "live_llm"}
    seen = set()
    for evidence in validator.get("setup_evidence", []):
        require(evidence["rollout_id"] not in seen, "duplicate setup receipt for a rollout")
        seen.add(evidence["rollout_id"])
        hot_paths = live.get(evidence["rollout_id"], {}).get("hot_paths", manifest["incremental_layer_profile"])
        require(bool(hot_paths), "setup evidence has no declared hot paths")
        require(evidence.get("validated") is True, "setup evidence must be a validated runtime receipt")
        receipt = inside(task, evidence["receipt_ref"])
        require(file_sha(receipt) == evidence["receipt_sha256"], "setup receipt hash differs")
        data = read_json(receipt)
        rid = evidence["rollout_id"]
        require(rid in traces and data["task_id"] == task.name and data["rollout_id"] == rid and
                data["step"] == evidence["step"], "setup receipt identity differs")
        checks = {c["path"]: c for c in data["checks"]}
        require(len(checks) == len(data["checks"]), "duplicate hot path in setup receipt")
        if rid in live:
            require(data.get("campaign_id") == evidence.get("campaign_id") == live[rid]["campaign_id"],
                    "setup receipt campaign differs")
        require(1 <= data["step"] <= len(traces[rid]), "setup receipt step is outside its trajectory")
        for hotpath in hot_paths:
            require(hotpath in checks and checks[hotpath]["exists"] is True and checks[hotpath]["size_bytes"] > 0,
                    "incremental hot path not confirmed on disk")
    if manifest["setup_checkpoint_step"] is not None:
        require(manifest["setup_status"] == "validated" and (task / "topologies/grpo_setup.json").exists(),
                "manifest claims an unverified setup checkpoint")


def validate_task(task, root=ROOT, repo=REPO, *, strict=False, raw_cache=None, verify_raw=False, live_raw_cache=None):
    manifest = read_json(task / "manifest.json")
    provenance = read_json(task / "provenance.json")
    schema_check(root, "manifest", manifest)
    schema_check(root, "provenance", provenance)
    require(manifest["task_id"] == provenance["task_id"] == task.name, "task identity mismatch")
    assets = read_json(task / "assets.lock.json")
    require(assets["task_id"] == task.name, "asset lock task identity mismatch")
    locks = {a["cache_key"]: a for a in assets["assets"]}
    require(len(locks) == len(assets["assets"]), "duplicate asset cache keys")
    for key, asset in locks.items():
        inside(Path("/cache"), key)
        require(len(asset["sha256"]) == 64 and all(c in "0123456789abcdef" for c in asset["sha256"]), "invalid asset SHA256")
        require(asset["url"].startswith("https://"), "asset URL must be HTTPS")
    oracle = read_json(task / "validator.json")
    require(oracle["task_id"] == task.name and bool(oracle["rules"]), "validator identity/rules missing")
    for asset in oracle["rules"].get("test_assets", []):
        require(locks.get(asset["cache_key"]) == asset, "official test asset is not locked")
    traces, public_hashes, legacy_count = {}, set(), 0
    for source in provenance["trajectories"]:
        rid = source["rollout_id"]
        require(rid not in traces, "duplicate rollout ID")
        path = inside(task, source["normalized_path"])
        require(path.parent == task.resolve() / "trajectories/normalized", "unexpected normalized path")
        require(file_sha(path) == source["normalized_sha256"], "normalized SHA256 mismatch")
        steps = read_jsonl(path)
        require(len(steps) == source["step_count"], "step count mismatch")
        for index, step in enumerate(steps, 1):
            schema_check(root, "trajectory_step", step)
            require(step["step_id"] == index, "non-contiguous step IDs")
            if "content_inline" in step:
                from common import sha256
                require(sha256(step["content_inline"].encode()) == step["content_sha256"], "file content digest mismatch")
        require(sequence_sha(steps) == source["sequence_sha256"], "action sequence hash mismatch")
        if source["split"] == "public_multi":
            from fetch_public_trajectories import source_rollout_id
            require(rid == source_rollout_id(source["repo_id"], source["revision"], source["source_path"], source["parser"]),
                    "public rollout ID is not derived from its exact source identity")
            require(source["source_kind"] in PUBLIC_KINDS, "non-public trajectory in public_multi")
            require(source["sequence_sha256"] not in public_hashes, "duplicate public sequence counted as an independent trajectory")
            public_hashes.add(source["sequence_sha256"])
            key = source["raw_cache_key"]
            require(key in locks and locks[key]["sha256"] == source["raw_sha256"], "raw source is not locked")
            require(locks[key]["url"] == source["source_url"], "source URL differs from asset lock")
            prefix = ("https://huggingface.co/datasets/" + source["repo_id"] + "/resolve/"
                      if source["source_kind"] == "public_hf_dataset" else "https://raw.githubusercontent.com/" + source["repo_id"] + "/")
            require(source["source_url"] == prefix + source["revision"] + "/" + quote(source["source_path"], safe="/@"),
                    "source URL is not an immutable canonical upstream URL")
            cached = inside(raw_cache, key) if raw_cache else None
            if verify_raw:
                require(cached is not None and cached.is_file(), "raw source missing; fetch it or supply --raw-cache-dir")
            if cached is not None and cached.is_file():
                from parsers import parse_file
                require(file_sha(cached) == source["raw_sha256"], "raw source SHA256 mismatch")
                reproduced, metadata = parse_file(cached, source["parser"])
                require(not metadata.get("task_id") or metadata["task_id"] == task.name,
                        "raw trajectory belongs to a different task")
                require(source["model_name"] == metadata["model_name"] and source["sampling_params"] == metadata["sampling_params"],
                        "model/sampling metadata cannot be reproduced from source")
                if "upstream_passed" in metadata:
                    require(source["upstream_passed"] is metadata["upstream_passed"], "upstream outcome differs from source")
                require(reproduced == steps, "normalized actions cannot be reproduced from the original source")
        elif source["split"] == "legacy_exp3":
            from import_legacy_exp3 import copy_bytes, normalize_legacy
            require(source["source_kind"] == "legacy_moti_deepseek_sample", "wrong legacy source kind")
            legacy_count += 1
            frozen = task / "trajectories/legacy_exp3"
            require(file_sha(frozen / "agent-sampling.json") == source["raw_sha256"], "legacy sampling hash mismatch")
            require(normalize_legacy(frozen, source["sampling_params"]["role"]) == steps, "legacy normalized commands changed")
            for record in source["source_files"]:
                require(file_sha(inside(frozen, record["path"])) == record["sha256"], "frozen legacy asset changed")
                if strict:
                    original = inside(repo, manifest["legacy_moti_ref"])
                    require(copy_bytes(original, record["path"]) == (frozen / record["path"]).read_bytes(),
                            "legacy asset differs from moti")
        else:
            require(source["source_kind"] == "live_llm_sample", "invalid live sampling provenance")
        traces[rid] = steps
    from live_validation import validate_live
    validate_live(task, root, traces, raw_cache=live_raw_cache, verify_raw=verify_raw)
    require(manifest["real_trajectory_count"] == len(public_hashes), "manifest public count differs")
    require(manifest["legacy_trajectory_count"] == legacy_count, "manifest legacy count differs")
    require(manifest["multi_trajectory_status"] == status_for(len(public_hashes)), "trajectory status inflation")
    require(not manifest["legacy_moti_ref"] or legacy_count == 7, "legacy task must retain seven paths")
    expected_files = {inside(task, p["normalized_path"]) for p in provenance["trajectories"]}
    require(set((task / "trajectories/normalized").glob("*.jsonl")) == expected_files, "orphan normalized trajectory")
    from build_topologies import expected_topologies
    expected = expected_topologies(task)
    actual = {p.name for p in (task / "topologies").glob("*.json")}
    historical = {"legacy_exp3_rollouts.json"} if manifest["legacy_moti_ref"] else set()
    require(actual == set(expected) | historical, "missing or unjustified topology file")
    for name, deterministic in expected.items():
        value = read_json(task / "topologies" / name)
        schema_check(root, "topology", value)
        validate_topology(value, traces)
        require(value == deterministic, "topology is not the deterministic construction from its actual sources")
    if historical:
        require((task / "topologies/legacy_exp3_rollouts.json").read_bytes() ==
                (task / "trajectories/legacy_exp3/rollouts.json").read_bytes(), "historical rollout map changed")
    eligible = sorted(v["topology_kind"] for v in expected.values() if v["topology_kind"] != "legacy_exp3_bpo")
    require(manifest["eligible_rollouts"] == eligible, "eligible rollout list differs")
    require(manifest["setup_checkpoint_step"] == expected.get("grpo_setup.json", {}).get("setup_checkpoint_step"),
            "manifest setup step differs from verified topology")
    require(manifest["recommended_primary_rollout"] is None or manifest["recommended_primary_rollout"] in eligible,
            "recommended mode is unavailable")
    if strict and manifest["asb_config_ref"]:
        from evaluation.workloads.contracts import adapter_spec
        from common import json_bytes, sha256
        from export_compat import adapter_config_locks
        require(manifest["asb_config_ref"] == f"evaluation/workloads/tasks/{task.name}/manifest.json",
                "ASB reference must name the canonical task")
        spec = adapter_spec(task)
        require(sha256(json_bytes(spec)) == manifest["compatibility"]["historical_sha256"],
                "historical ASB adapter has changed")
        adapter_config_locks(spec["adapter"], assets)
        for reference in assets.get("local_source_files", []):
            require(file_sha(inside(repo, reference["path"])) == reference["sha256"], "adapter config drift")
    from catalog import GROUPS
    if strict and any(task.name in group for group in GROUPS.values()):
        from task_inputs import validate_contract
        validate_contract(task)
    validate_setup(task, manifest, traces)
    return len(public_hashes), legacy_count


def main():
    parser = task_parser(__doc__)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--raw-cache-dir", type=Path, default=ROOT / ".artifacts/public")
    parser.add_argument("--verify-raw", action="store_true", help="require cached originals and reparse every public trace")
    parser.add_argument("--live-raw-cache-dir", type=Path, help="artifact root containing live_sampling/")
    parser.add_argument("--allow-extra-tasks", action="store_true", help="allow additional manifest-based task directories")
    args = parser.parse_args()
    tasks = task_dirs(args)
    if args.all:
        from catalog import GROUPS
        declared = {t for g in GROUPS.values() for t in g}
        selected = {t.name for t in tasks}
        require(declared <= selected if args.allow_extra_tasks else declared == selected,
                "task catalog coverage differs; use --allow-extra-tasks for additional tasks")
        pins = {(s["repo_id"], s["revision"], s["source_kind"]) for s in read_json(args.root / "sources.lock.json")["sources"]}
        for task in tasks:
            for source in read_json(task / "provenance.json")["trajectories"]:
                if source["split"] == "public_multi":
                    require((source["repo_id"], source["revision"], source["source_kind"]) in pins, "trajectory revision not present in sources.lock.json")
    for path in args.root.rglob("*"):
        if any(part in {".artifacts", "__pycache__", ".pytest_cache"} for part in path.relative_to(args.root).parts):
            continue
        if path.is_file():
            check_size(path, MAX_BYTES if args.strict else 1024 * 1024)
    public, legacy = 0, 0
    for task in tasks:
        try:
            p, l = validate_task(task, args.root, strict=args.strict, raw_cache=args.raw_cache_dir,
                                 verify_raw=args.verify_raw, live_raw_cache=args.live_raw_cache_dir)
        except (ValueError, KeyError, OSError) as error:
            raise ValueError(f"{task.name}: {error}") from error
        public += p
        legacy += l
    from evaluation.workloads.contracts import load_tasks
    load_tasks(args.root / "tasks")
    print(f"PASS tasks={len(tasks)} public={public} legacy={legacy} strict={args.strict} verify_raw={args.verify_raw}")


if __name__ == "__main__":
    main()
