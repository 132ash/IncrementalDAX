#!/usr/bin/env python3
"""Collect an immutable v2 campaign on upstream AgentENV. The default is offline."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import sys
import uuid

from common import REPO, ROOT, inside, read_json
from deepseek_client import BASH_TOOL, assert_no_secrets
from group_resume import campaign_lock, publish_pause, read_pause
from live_config import identifier
from model_client import DEFAULT_PROFILE, PROVIDERS, Provider, completion_reservation, initial_messages, provider_config
from sampling import DEFAULTS, Sampler, budgets
from task_inputs import PUBLIC, admit, gaps
from evaluation.rollout.backends import a_options, add_a_arguments, backend_options, UPSTREAM, require_upstream
from evaluation.rollout.events import identity
from evaluation.rollout.history import SELECTION
from evaluation.rollout.replay.tvcache import validate_cache_policy

PILOT = ROOT / "profiles/v2/pilot.json"
STRATEGIES = ("cold-grpo", "setup-prefix", "branch-uniform", "bpo", "beam-search", "mcts")


def resolve_plan(args, plan):
    overrides = {k: getattr(args, k) for k in DEFAULTS if hasattr(args, k)}
    if args.pilot:
        if args.strategy or any(DEFAULTS[k] is not None for k in overrides):
            raise ValueError("--pilot fixes the rollout shape. Use --task for custom strategies")
        case = plan["cases"][args.pilot]
        args.task, args.strategy = case["task"], case["strategy"]
        overrides = plan["defaults"] | case["limits"] | overrides
    args.strategy = args.strategy or "cold-grpo"
    limits = budgets(args.strategy, overrides)
    if args.pilot and limits["groups"] != 1:
        raise ValueError("a pilot must contain exactly one group")
    return limits


def metadata(campaign, strategy, limits, cfg, task, build_id, *, repo_guidance=False, complete_leaves=True, guide=None, branch_turn=None):
    from evaluation.rollout.matrix import host_identity
    host = host_identity()
    m = task["manifest"]
    e = m["execution"]
    inputs = [*e.get("static_inputs", []), *e["uploads"]]
    system = initial_messages(task["prompt"], inputs, repo_guidance=repo_guidance, guide=guide)[0]["content"]
    # A paused search must never resume with a different scheduler or leaf policy.
    options = {}
    if guide:
        options["guide"] = guide
    if branch_turn:
        options["branch_turn"] = branch_turn
    if repo_guidance:
        options["repo_guidance"] = True
    if strategy in ("beam-search", "mcts"):
        options["complete_leaves"] = complete_leaves
    if strategy == "beam-search":
        options["beam_schedule"] = "bounded-waves-v1"
    policy = [cfg, limits, strategy, system, BASH_TOOL]
    if options:
        policy.append(options)
    return dict(campaign_id=campaign, task_id=m["task_id"], source="live_llm", strategy=strategy,
                backend=UPSTREAM, build_id=build_id, host=host, host_id=identity(host), budgets=limits, image=m["image"],
                resources=dict(memory_mib=m["resources"]["memory_mib"], vcpu=m["resources"]["vcpus"]),
                provider_config=cfg, policy_id=identity(policy), **options,
                task_version=identity([m, task["verify"]]), prompt_id=e["prompt_sha256"],
                system_id=identity(system), tool_schema_id=identity(BASH_TOOL), arrival_policy="closed-loop",
                shell="persistent-bash", clock="monotonic_ns", architecture=e["architecture"],
                cwd=e["cwd"], env=e.get("env", {}), network=e["network"], bootstrap=e["bootstrap"],
                uploads=e["uploads"], static_inputs=e.get("static_inputs", []))


async def collect(args, task, campaign, limits, cfg):
    provider = Provider(cfg, limits)
    from evaluation.rollout.runtime import load_asb_runtime, resolve_target
    from evaluation.rollout.matrix import target_identity
    run_case = load_asb_runtime().run_case
    options = read_json(args.target) if args.target else {}
    options.setdefault("require_prepared", True)
    target = resolve_target(UPSTREAM, backend_options(options, UPSTREAM, args))
    meta = metadata(campaign, args.strategy, limits, cfg, task, target["build_id"],
                    repo_guidance=args.repo_guidance, complete_leaves=args.complete_leaves,
                    guide=args.guide, branch_turn=args.branch_turn)
    if args.cache_policy:
        meta["cache_policy"] = args.cache_policy
    meta["sampling_config_id"] = target_identity(UPSTREAM, target, meta)
    directory = REPO / "evaluation/.artifacts/sampling" / meta["task_id"] / campaign
    meta.update(sampling_a_settings=a_options(target), sampling_cold=target["drop_host_caches"])
    case = dict(**a_options(target), backend=UPSTREAM, build_id=target["build_id"], workload=meta["task_id"],
                config_id=meta["sampling_config_id"], host_id=meta["host_id"], monitor_profile="light")
    workload = dict(spec=dict(task_id=meta["task_id"], image=meta["image"], branch_type=meta["strategy"],
                              **meta["resources"]), uploads=task["uploads"], bootstrap=meta["bootstrap"],
                    cwd=meta["cwd"], env=meta["env"], input_digest=meta["task_version"])
    if not args.resume:
        if directory.exists():
            raise ValueError("existing campaign retained; only a confirmed pause supports --resume")
        provider.enable_online()
    with campaign_lock(directory, args.resume):
        state = None
        measurement = directory / "measurement"
        if args.resume:
            state = read_pause(directory, meta, args.pause_after_groups)
            provider.enable_online()
            measurement = directory / ("measurement-" + uuid.uuid4().hex)
        # Never let child service processes inherit model credentials.
        for _, key_variable in PROVIDERS.values():
            os.environ.pop(key_variable, None)
        sampler = Sampler(None, meta, task, provider, directory, resume=state, pause_after=args.pause_after_groups)
        def make_engine(backend, policy):
            sampler.backend = backend
            return sampler
        result = await run_case(case, workload, dict(mode="campaign"), target, measurement, engine_factory=make_engine)
        if result["status"] == "PAUSED":
            publish_pause(sampler, result)
    summary = {key: result.get(key) for key in ("status", "campaign", "completed_groups", "samples",
               "distinct_paths", "peak_live_vms", "successes", "unverified", "setup_not_covered",
               "requests", "reported_tokens", "unknown_usage_attempts", "estimated_cost_usd", "error")}
    summary["terminal_reasons"] = Counter(t["terminal_reason"] for t in result.get("terminals", []))
    print(json.dumps(summary))
    return int(result["status"] not in ("PASS", "PAUSED"))


def main(argv=None):
    plan = read_json(PILOT)
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--task")
    source.add_argument("--task-dir", type=Path)
    source.add_argument("--pilot", choices=tuple(plan["cases"]),
                        help="one small workload with a fixed rollout strategy and group size")
    parser.add_argument("--backend", default=UPSTREAM)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--resume", action="store_true", help="continue after a confirmed clean group boundary")
    parser.add_argument("--pause-after-groups", type=int, help="drain after this many cumulative groups")
    parser.add_argument("--provider-profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="override DeepSeek thinking mode")
    parser.add_argument("--reasoning-effort", help="override the profile for this entire campaign")
    add_a_arguments(parser)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--cache-policy", type=Path, help="freeze a deterministic cold-group command allowlist")
    parser.add_argument("--asset-cache", type=Path, default=PUBLIC)
    parser.add_argument("--strategy", choices=STRATEGIES, help="default: cold-grpo")
    guidance = parser.add_mutually_exclusive_group()
    guidance.add_argument("--dag-guide", action="store_true", help="use the fixed task-stage opening for BPO")
    guidance.add_argument("--history-guide", action="store_true",
                          help="sample cold paths sequentially with group-local, variable-length references")
    parser.add_argument("--branch-turn", type=int, help="BPO decision boundary after this complete turn")
    parser.add_argument("--repo-guidance", action="store_true",
                        help="give regression tasks general checkout and testing guidance")
    parser.add_argument("--complete-leaves", action=argparse.BooleanOptionalAction, default=None,
                        help="let each search leaf finish in its own VM (default). Disable only for depth checks")
    run = parser.add_mutually_exclusive_group()
    run.add_argument("--online", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    for key in DEFAULTS:
        parser.add_argument("--" + key.replace("_", "-"), type=float if key == "max_cost_usd" else int,
                            default=argparse.SUPPRESS, help="optional, unlimited by default" if DEFAULTS[key] is None else None)
    args = parser.parse_args(argv)
    try:
        require_upstream(args.backend)
        campaign = identifier(args.campaign_id)
        if args.resume and not args.online:
            raise ValueError("resume requires explicit --online")
        limits = resolve_plan(args, plan)
        if args.pause_after_groups is not None and not 0 < args.pause_after_groups < limits["groups"]:
            raise ValueError("--pause-after-groups must be positive and below --groups")
        task = args.task_dir or inside(ROOT / "tasks", identifier(args.task))
        args.guide = read_json(PILOT.with_name("dag4.json"))[task.name] if args.dag_guide else None
        if args.history_guide:
            if args.strategy != "cold-grpo" or args.cache_policy or limits["groups"] != 1:
                raise ValueError("--history-guide requires one cold-grpo group and no online cache policy")
            rules = read_json(PILOT.with_name("dag4.json"))[task.name]
            args.guide = dict(mode="history", selection=SELECTION, guidance=rules["guidance"])
        if args.strategy == "bpo":
            if not args.branch_turn or args.branch_turn < 1 or limits["group_size"] < 2:
                raise ValueError("bpo needs a positive --branch-turn and --group-size >= 2 including the trunk")
        elif args.branch_turn is not None:
            raise ValueError("--branch-turn requires bpo")
        search = args.strategy in ("beam-search", "mcts")
        if args.complete_leaves is not None and not search:
            raise ValueError("--complete-leaves requires beam-search or mcts")
        if args.complete_leaves is None:
            args.complete_leaves = search
        if args.repo_guidance and read_json(task / "validator.json").get("verification", {}).get("kind") != "regression":
            raise ValueError("--repo-guidance requires a regression task")
        config = provider_config(args.provider_profile)
        if args.thinking:
            if config["provider"] != "deepseek":
                raise ValueError("--thinking requires a DeepSeek profile")
            config["thinking"] = args.thinking
        if args.reasoning_effort is not None:
            if config.get("thinking") == "disabled":
                raise ValueError("--reasoning-effort requires thinking to be enabled")
            config = provider_config(dict(config, reasoning_effort=args.reasoning_effort))
        if args.cache_policy:
            if args.strategy != "cold-grpo":
                raise ValueError("TVCache requires cold-grpo")
            args.cache_policy = validate_cache_policy(read_json(args.cache_policy))
            assert_no_secrets(args.cache_policy)
        if not args.online:
            # v1 directories can be inspected, but must be upgraded before admission.
            missing = gaps(task, cache=args.asset_cache, strategy=args.strategy) if \
                (task / "prompt.json").exists() else ["v2 task contract"]
            options = backend_options(read_json(args.target) if args.target else {}, UPSTREAM, args)
            print(json.dumps(dict(dry_run=True, task_id=task.name, backend=UPSTREAM, strategy=args.strategy,
                                  require_prepared=options.get("require_prepared", True),
                                  repo_guidance=args.repo_guidance, complete_leaves=args.complete_leaves,
                                  guide=args.guide, branch_turn=args.branch_turn,
                                  sampling_a_settings=a_options(options), budgets=limits,
                                  provider=config["provider"], model=config["model"],
                                  thinking=config.get("thinking"), reasoning_effort=config["reasoning_effort"],
                                  max_completion_tokens=config["max_completion_tokens"],
                                  max_context_tokens=config["max_context_tokens"],
                                  completion_reserved_tokens=completion_reservation(config), missing=missing)))
            return 0
        contract = admit(task, args.strategy, args.asset_cache)
        identifier(contract["manifest"]["task_id"])
        if contract["manifest"]["task_id"] != task.name:
            raise ValueError("task identity mismatch")
        return asyncio.run(collect(args, contract, campaign, limits, config))
    except (OSError, KeyError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
