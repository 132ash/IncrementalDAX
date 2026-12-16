"""Resolve per-case identities and feed frozen events directly to the AgentENV runner."""
import asyncio
import itertools
import json
import platform
from pathlib import Path
import random

from .backends import (A_DEFAULTS, MAIN_BACKENDS, UPSTREAM, VARIANTS, a_options, ablation_policy,
                       backend_options, get_profile, require_upstream)
from .comparison import is_ablation, policy_error
from .diagnostics import captured_feedback
from .events import check, identity, load_campaign
from .replay import Replay, timing_plan, wait_ns
from .replay.engine import check_replay_input, tool_check
from .replay.cache_control import load_control
from .replay.cluster import ClusterReplay, load_mix
from .replay.tvcache import validate_cache_policy

ROOT = Path(__file__).resolve().parents[2]


def validate_receipt(case, result):
    """Verify the recorded identity before merging planner fields or skipping a case."""
    if is_ablation(case) or is_ablation(result):
        check(case.get("backend") in VARIANTS.values(), "unknown ablation backend")
        for key, expected in ablation_policy(case["backend"], lower_direct=case.get("a_direct_io"), fair=case.get("fair", False)).items():
            check(case.get(key) == result.get(key) == expected, "different ablation setting: " + key)
        for key in ("batch", "scenario", "sequence"):
            check(case.get(key) and case[key] == result.get(key), "different ablation " + key)
        check(case.get("cold") is False and case.get("require_prepared") is True
              and case["case_id"] == identity({k: v for k, v in case.items() if k != "case_id"})[:20],
              "inconsistent ablation case")
    check(result.get("cache_control_id") == case.get("cache_control_id"), "different cache control")
    if any(key in obj for key in A_DEFAULTS for obj in (case, result)):
        for key in A_DEFAULTS:
            check(type(case.get(key)) is bool and case[key] is result.get(key), "different A setting: " + key)
    if "storage" in case:
        check(result.get("storage") == case["storage"], "campaign receipt differs on storage")
    for key in ("case_id", "backend", "build_id", "config_id", "host_id", "events_sha256"):
        check(result.get(key) and result[key] == case[key], "campaign receipt differs on " + key)
    if result.get("status") == "PASS":
        if "hf_input" in case:
            check(result.get("parent_policy") == case["parent_policy"] and
                  result.get("physical_restores") == case["expected_restores"],
                  "different HF parent policy or physical restore count")
        if "checkpoint_pause_ns" in case:
            check(result.get("checkpoint_pause_ns") == case["checkpoint_pause_ns"], "different checkpoint pause")
        if case.get("require_prepared"):
            check(all(result.get(k) is True for k in ("require_prepared", "image_cache_reused",
                                                       "prepared_cache_verified")), "missing prepared image receipt")
        if "tool_check" in case:
            check(result.get("tool_check") == case["tool_check"], "different tool checks")
            if case["tool_check"] == "execution":
                check(type(result.get("planned_tools")) is int and result["planned_tools"] == result.get("returned_tools"),
                      "incomplete tool execution")
        if any(k in case for k in A_DEFAULTS):
            error = policy_error(result)
            if error:
                raise ValueError(error)
        counts = ("expected_rollouts", "completed_rollouts", "verified_rollouts", "successful_rollouts")
        check(all(type(result.get(k)) is int and result[k] >= 0 for k in counts),
              "missing terminal counts")
        check(result.get("trace_version") == 2 and result.get("run_id") and
              result.get("replay_equivalent") is True and result.get("infra_status") == "ok" and
              result["successful_rollouts"] <= result["verified_rollouts"] <= result["completed_rollouts"]
              == result["expected_rollouts"] == case.get("expected_rollouts", result["expected_rollouts"]),
              "incomplete replay receipt")
        check(result.get("service_cleanup", {}).get("verified") is True, "missing cleanup receipt")
        if case["verify"]:
            check(result.get("verified_rollouts") == result.get("expected_rollouts"),
                  "missing terminal verification")


def host_identity():
    def read(path):
        p = Path(path)
        return p.read_text().strip() if p.is_file() else "unknown"
    return dict(machine=platform.machine(), hostname=platform.node(), kernel=platform.release(),
                version=platform.version(), kvm=read("/sys/module/kvm/srcversion"),
                kvm_intel=read("/sys/module/kvm_intel/srcversion"), kvm_amd=read("/sys/module/kvm_amd/srcversion"))


def target_identity(backend, target, meta):
    """Keep run IDs, registry credentials, cache directories and local mount points out."""
    keys = ("build_id", "build_flavor", "tools_version", "envd_version", "ksm_policy",
            "cpu_frequency_settings")
    effective = {key: target.get(key) for key in keys}
    if is_ablation(target):
        effective.update({k: target[k] for k in ablation_policy(backend, fair=target.get("fair", False))})
        effective["require_prepared"] = target["require_prepared"]
    if "hf_input" in meta:
        effective.update(parent_policy=target["parent_policy"], hf_input=meta["hf_input"])
    # Preserve IDs for existing campaigns in the original directories. For
    # relocated measurements, bind the device and filesystem, not local paths.
    if not target.get("default_storage", True):
        effective["storage"] = target["storage"]
    image = target.get("images", {}).get(meta["task_id"], meta["image"])
    return identity(dict(profile=get_profile(backend, fair=target.get("fair", False), **a_options(target)), target=effective, image=image,
                         resources=meta["resources"], cwd=meta.get("cwd", "/"),
                         env=meta.get("env", {}), network=meta.get("network", "offline"),
                         bootstrap=meta.get("bootstrap", []), uploads=meta.get("uploads", [])))


def campaign_cases(meta, backends, rounds, *, wait="recorded", monitor="light",
                   targets=None, host=None, seed=0, cache=False, verify=False, memory_cap=None,
                   mix=None, expected_rollouts=None, control_id=None, checkpoint_pause_ns=0):
    check_replay_input(meta)
    check(rounds > 0 and backends and len(set(backends)) == len(backends), "empty or duplicate matrix axis")
    wait_ns(dict(observed_wait_ns=0, attempts=[]), wait)
    check(checkpoint_pause_ns >= 0 and not (checkpoint_pause_ns and (mix or cache)),
          "checkpoint pause requires a single campaign and a nonnegative duration")
    if cache:
        check(mix is None, "TVCache is scoped to one cold campaign")
        validate_cache_policy(meta.get("cache_policy", {}), require_commands=meta["source"] == "live_llm")
        check(meta["strategy"] == "cold-grpo" and meta.get("cache_policy", {}).get("deterministic") is True,
              "TVCache needs a declared deterministic cold group")
    settings = a_options((targets or {}).get(backends[0] if "hf_input" in meta else UPSTREAM, {}))
    fair = (targets or {}).get(backends[0], {}).get("fair", False)
    profiles = {b: get_profile(b, fair=fair, **settings) for b in backends}
    strict = any(is_ablation(dict((targets or {}).get(b, {}), backend=b)) for b in backends)
    if strict:
        check(targets and all(b in targets for b in backends)
              and mix is None and not cache and control_id is None and memory_cap is None and monitor == "light"
              and verify and wait == "zero" and expected_rollouts == 4 and checkpoint_pause_ns == 100_000_000,
              "ablation requires verified zero-wait four-path replay with 100 ms checkpoint pause")
        first = targets[backends[0]]
        # The lower-direct sensitivity run has its own label and never enters the four-way plan.
        direct = settings["a_direct_io"]
        if fair and "hf_input" in meta:
            check(direct and len(backends) == rounds == 1 and backends[0] in (VARIANTS["S"], VARIANTS["C"], UPSTREAM)
                  and meta["strategy"] == "oracle-tvcache" and meta["task_id"] == "hf-model-inference"
                  and first.get("parent_policy") in ("restore", "resume") and first.get("hf_counters") is True,
                  "invalid controlled HF replay")
        elif fair:
            check(direct and set(backends) == set(VARIANTS.values()) and rounds == 2,
                  "fair replay requires the two complete four-way rounds")
        else:
            check(not direct or list(backends) == [UPSTREAM], "A-lower must be planned separately")
        for name in backends:
            target = targets[name]
            policy = ablation_policy(name, lower_direct=direct, fair=fair)
            check(target.get("fair", False) is fair and all(target.get(k) == v for k, v in policy.items())
                  and target.get("require_prepared") is True and not target.get("drop_host_caches")
                  and all(target.get(k) and target[k] == first.get(k) for k in ("batch", "scenario"))
                  and a_options(target) == dict(A_DEFAULTS, a_direct_io=direct), "inconsistent ablation settings for " + name)
    orders = [tuple(backends), tuple(reversed(backends))]
    if len(backends) == 3 and rounds > 1:
        # One balanced block covers all six positions, including carry-over pairs.
        orders = list(itertools.permutations(backends))
        random.Random(seed).shuffle(orders)
    members = [m for m, _ in mix.campaigns] if mix else [meta]
    tasks = [m["task_id"] for m in members]
    config_ids = {}
    for name in backends:
        target = (targets or {}).get(name, {})
        configs = [target_identity(name, target, m) for m in members]
        config_ids[name] = identity(configs) if mix else configs[0]
    campaign_id = "cluster-mix" if mix else meta["campaign_id"]
    campaign_identity = identity(mix.describe() if mix else meta)
    event_id = mix.events_sha256 if mix else meta["events_sha256"]
    resources = [m["resources"] for m in members] if mix else meta["resources"]
    cases = []
    for i in range(rounds):
        for name in orders[i % len(orders)]:
            target = (targets or {}).get(name, {})
            row = dict(**settings, backend=name, build_id=target.get("build_id"), build_flavor=profiles[name]["build_flavor"],
                       host_id=identity(host) if host else None, config_id=config_ids[name],
                       workload=",".join(tasks), workloads=tasks, rollout="cluster-mix" if mix else meta["strategy"],
                       round=i+1, think_time=wait, monitor_profile=monitor, cache=cache, verify=verify,
                       cold=target.get("drop_host_caches", False), memory_cap_gib=memory_cap,
                       events_sha256=event_id, campaign_id=campaign_id,
                       campaign_identity=campaign_identity, resources=resources, source=meta["source"])
            if expected_rollouts is not None:
                row["expected_rollouts"] = expected_rollouts
            if checkpoint_pause_ns:
                row["checkpoint_pause_ns"] = checkpoint_pause_ns
            if control_id is not None:
                row["cache_control_id"] = control_id
            if not target.get("default_storage", True):
                row["storage"] = target["storage"]
            if target.get("require_prepared"):
                row["require_prepared"] = True
                if target.get("storage"):
                    row["storage"] = target["storage"]
            row["tool_check"] = "per-campaign" if mix else tool_check(meta, cache)
            if strict:
                row.update(ablation_policy(name, lower_direct=direct, fair=fair), batch=target["batch"], scenario=target["scenario"],
                           sequence=len(cases) + 1)
            if strict and "hf_input" in meta:
                row.update(hf_input=meta["hf_input"]["input"], parent_policy=target["parent_policy"],
                           expected_restores=target["expected_restores"], sequence=target["sequence"])
            row["case_id"] = identity(row)[:20]
            cases.append(row)
    return cases


def campaign_workload(meta, cache=None):
    spec = dict(task_id=meta["task_id"], image=meta["image"], branch_type=meta["strategy"],
                **meta["resources"])
    uploads = []
    if meta.get("uploads"):
        from evaluation.workloads.contracts import resolve_uploads
        uploads = resolve_uploads(meta["uploads"], cache=cache)
    return dict(spec=spec, uploads=uploads, bootstrap=meta.get("bootstrap", []),
                env=meta.get("env", {}), cwd=meta.get("cwd", "/"), input_digest=meta["events_sha256"])


def validate_sampling_target(meta, target, *, reference):
    """Only a reference run purports to recreate the original sampling host setup."""
    if not reference:
        return
    check(target["build_id"] == meta["build_id"], "sampling build differs from replay A")
    if "sampling_cold" in meta:
        check(target.get("drop_host_caches", False) is meta["sampling_cold"],
              "reference cache policy differs from capture")
    recorded = meta.get("sampling_a_settings")
    if recorded is not None:
        check(set(recorded) == set(A_DEFAULTS), "incomplete A settings in capture")
        recorded = a_options(recorded)
        check(a_options(target) == recorded, "reference A switches differ from capture")
    original = dict(target, **(recorded or {}))
    check(meta.get("sampling_config_id") == target_identity(UPSTREAM, original, meta),
          "effective sampling configuration differs from A")


def campaign_targets(args, backends, *, require_prepared=False):
    """Bind all rows to the same A settings, even when planning without a build."""
    from .runtime import resolve_target, storage_layout

    target = {"idax_root": str(ROOT / "IDAX_sandbox"), "drop_host_caches": False,
              "require_prepared": require_prepared}
    if args.target:
        target.update(json.loads(args.target.read_text()))
    if UPSTREAM not in backends:
        check(not (args.a_direct_io or args.a_damon), "A switches require agentenv-upstream")
    options = {name: backend_options(target, name, args) for name in backends}
    flags = a_options(options.get(UPSTREAM, {}))
    for name, settings in options.items():
        settings.update(flags)
        if args.execute:
            options[name] = resolve_target(name, settings)
        elif "runtime_root" in settings or "image_cache_root" in settings:
            settings.update(storage_layout(name, settings))
    return options


def run_campaign(args, execute_matrix, run_case, write_json):
    mix = load_mix(args.cluster_mix) if args.cluster_mix else None
    campaigns = mix.campaigns if mix else (load_campaign(args.campaign),)
    meta, events = campaigns[0]
    context = mix.describe() if mix else meta
    check(not any((args.workloads, args.inputs_map, args.rollout_plans, args.rollouts, args.group_size,
                   args.think_time)), "campaign supplies tasks, group size, strategy and model waits")
    backends = args.backends.split(",") if args.backends else list(MAIN_BACKENDS)
    if args.reference:
        if args.backends:
            for name in backends:
                require_upstream(name)
        backends = [UPSTREAM]
    wait, monitor = args.wait or "recorded", args.monitor_profile or "light"
    verify = args.reference or args.verify is not False or monitor == "audit" or meta["source"] == "fixture"
    if args.reference:
        check(wait == "recorded" and not args.tvcache, "reference replay requires recorded waits and no cache")
    control = None
    if args.tvcache_control:
        check(args.tvcache and not mix, "--tvcache-control requires --tvcache and one cold campaign")
        control = load_control(args.tvcache_control, meta, events)
    paired = meta["source"] == "live_llm" and set(backends) == set(MAIN_BACKENDS)
    rounds = (2 if paired else 1) if args.rounds is None else args.rounds
    if args.memory_cap_gib is not None:
        check(args.memory_cap_gib > 0, "memory cap must be positive")
    host = host_identity()
    targets = campaign_targets(args, backends, require_prepared=paired and not mix)
    if paired:
        a, c = (targets[b] for b in MAIN_BACKENDS)
        for key in ("require_prepared", "drop_host_caches", "cpu_frequency_settings", "storage"):
            check(a.get(key) == c.get(key), "inconsistent system comparison setting: " + key)
    if args.execute and UPSTREAM in targets:
        for member, _ in campaigns:
            if member["source"] == "live_llm" or "sampling_config_id" in member:
                validate_sampling_target(member, targets[UPSTREAM], reference=args.reference)
    expected = sum(e["kind"] == "TERMINAL" and e["payload"].get("sample", True)
                   for _, group in campaigns for e in group)
    cases = campaign_cases(meta, backends, rounds, wait=wait, monitor=monitor, targets=targets, host=host,
                           seed=args.seed, cache=args.tvcache, verify=verify, memory_cap=args.memory_cap_gib,
                           mix=mix, expected_rollouts=expected, control_id=identity(control) if control else None,
                           checkpoint_pause_ns=getattr(args, "checkpoint_pause_ms", 0) * 10**6)
    args.output.mkdir(parents=True, exist_ok=True)
    if not args.execute:
        timing = mix.timing(wait) if mix else timing_plan(events, wait)
        write_json(args.output / "plan.json", dict(execution="NOT_EXECUTED", cases=cases,
                                                   timing=timing, host=host, campaign=context))
        print("planned=" + str(len(cases)))
        return 0
    workloads = [campaign_workload(m, args.asset_cache) for m, _ in campaigns]
    plan = mix.plan(workloads) if mix else dict(mode="campaign")
    # Only the immediate reference needs the capture journal for diagnosis.
    original = captured_feedback(args.campaign, events) if args.reference and not mix else None

    async def runner(case, directory):
        def engine(backend, policy):
            if mix:
                return ClusterReplay(backend, mix, wait=wait, monitor=policy, verify=verify)
            return Replay(backend, campaigns[0], wait=wait, monitor=policy, verify=verify,
                          checkpoint_pause_ns=case.get("checkpoint_pause_ns", 0),
                          cache=args.tvcache, control=control, original_feedback=original)
        target = targets[case["backend"]]
        return await run_case(case, workloads[0], plan, target, directory,
                              engine_factory=engine, memory_cap_gib=args.memory_cap_gib)

    result = asyncio.run(execute_matrix(cases, args.output, runner, context=dict(host=host, campaign=context),
                                        resume=args.resume, retry_failed=args.retry_failed))
    print("status=" + result["status"])
    return 0 if result["status"] == "PASS" else 1
