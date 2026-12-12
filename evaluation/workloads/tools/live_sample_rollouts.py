#!/usr/bin/env python3
"""Collect an immutable v2 campaign on upstream AgentENV. The default is offline."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import uuid

from common import REPO, ROOT, inside, read_json
from deepseek_client import BASH_TOOL, assert_no_secrets
from group_resume import campaign_lock, publish_pause, read_pause
from live_config import identifier
from model_client import DEFAULT_PROFILE, OUTPUT_GUIDANCE, PROVIDERS, Provider, initial_messages, provider_config
from sampling import DEFAULTS, Sampler, budgets
from task_inputs import PUBLIC, admit, gaps
from evaluation.rollout.backends import a_options, add_a_arguments, backend_options, UPSTREAM, require_upstream
from evaluation.rollout.events import identity
from evaluation.rollout.tvcache import validate_cache_policy
from evaluation.rollout.feedback_policy import POLICIES


def metadata(campaign, strategy, limits, cfg, task, build_id, *, output_guidance=None):
    from evaluation.rollout.matrix import host_identity
    host = host_identity()
    m = task["manifest"]
    e = m["execution"]
    system = initial_messages(task["prompt"], e["uploads"], output_guidance=output_guidance)[0]["content"]
    meta = dict(campaign_id=campaign, task_id=m["task_id"], source="live_llm", strategy=strategy,
                backend=UPSTREAM, build_id=build_id, host=host, host_id=identity(host), budgets=limits, image=m["image"],
                resources=dict(memory_mib=m["resources"]["memory_mib"], vcpu=m["resources"]["vcpus"]),
                provider_config=cfg, policy_id=identity([cfg, limits, strategy, system, BASH_TOOL]),
                task_version=identity([m, task["verify"]]), prompt_id=e["prompt_sha256"],
                system_id=identity(system), tool_schema_id=identity(BASH_TOOL), arrival_policy="closed-loop",
                shell="persistent-bash", clock="monotonic_ns", architecture=e["architecture"],
                cwd=e["cwd"], env=e.get("env", {}), network=e["network"], bootstrap=e["bootstrap"], uploads=e["uploads"])
    if output_guidance is not None:
        meta["output_guidance"] = output_guidance
    return meta


async def collect(args, task, campaign, limits, cfg):
    provider = Provider(cfg, limits)
    from evaluation.rollout.runtime import resolve_target
    from evaluation.rollout.matrix import target_identity
    sys.path.insert(0, str(REPO / "evaluation/AgentSandboxBench/scripts"))
    from evaluation_runtime import run_case
    options = read_json(args.target) if args.target else {}
    target = resolve_target(UPSTREAM, backend_options(options, UPSTREAM, args))
    meta = metadata(campaign, args.strategy, limits, cfg, task, target["build_id"],
                    output_guidance=args.output_guidance)
    if args.feedback_policy != "strict":
        meta["feedback_policy"] = args.feedback_policy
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
    print(json.dumps({key: result.get(key) for key in ("status", "campaign", "completed_groups", "samples", "successes",
                     "requests", "estimated_cost_usd", "error")}))
    return int(result["status"] not in ("PASS", "PAUSED"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--task")
    source.add_argument("--task-dir", type=Path)
    parser.add_argument("--backend", default=UPSTREAM)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--resume", action="store_true", help="continue after a confirmed clean group boundary")
    parser.add_argument("--pause-after-groups", type=int, help="drain after this many cumulative groups")
    parser.add_argument("--provider-profile", type=Path, default=DEFAULT_PROFILE)
    add_a_arguments(parser)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--feedback-policy", choices=POLICIES, default="strict",
                        help="Freeze comparison rules before sampling. Model inputs are always verbatim.")
    parser.add_argument("--output-guidance", choices=OUTPUT_GUIDANCE,
                        help="Add versioned advice on reproducible Bash output to the system prompt.")
    parser.add_argument("--cache-policy", type=Path, help="freeze a deterministic cold-group command allowlist")
    parser.add_argument("--asset-cache", type=Path, default=PUBLIC)
    parser.add_argument("--strategy", default="cold-grpo",
                        choices=["cold-grpo", "setup-prefix", "branch-uniform", "beam-search", "mcts"])
    run = parser.add_mutually_exclusive_group()
    run.add_argument("--online", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    for key, default in DEFAULTS.items():
        parser.add_argument("--" + key.replace("_", "-"), type=type(default), default=default)
    args = parser.parse_args(argv)
    try:
        require_upstream(args.backend)
        campaign = identifier(args.campaign_id)
        if args.resume and not args.online:
            raise ValueError("resume requires explicit --online")
        if args.pause_after_groups is not None and not 0 < args.pause_after_groups < args.groups:
            raise ValueError("--pause-after-groups must be positive and below --groups")
        task = args.task_dir or inside(ROOT / "tasks", identifier(args.task))
        limits = budgets(args.strategy, {key: getattr(args, key) for key in DEFAULTS})
        config = provider_config(args.provider_profile)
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
                                  sampling_a_settings=a_options(options), budgets=limits, provider=config["provider"], feedback_policy=args.feedback_policy,
                                  output_guidance=args.output_guidance, missing=missing)))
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
