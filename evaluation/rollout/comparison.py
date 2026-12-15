"""Pair accepted repeats within their measurement scope. Missing evidence stays missing."""
from collections import Counter, defaultdict
import json
import re

from .backends import (A_DEFAULTS, DROP, GUEST_LIMITS, MAIN_BACKENDS, STATIC, VARIANTS,
                       ablation_policy, get_profile)

A, C = MAIN_BACKENDS
ABLATION_PAIRS = {(A, C): "system", (A, DROP): "guest-drop", (STATIC, C): "incremental",
                  (DROP, STATIC): "static-vs-drop"}
MATCH = ("campaign_identity", "events_sha256", "source_split", "workload", "rollout", "resources", "think_time", "tool_check",
         "cold", "monitor_profile", "round", "verify", "cache_enabled", "cache_control_id", "memory_cap_gib",
         "checkpoint_pause_ns", *A_DEFAULTS, "fair", "batch", "scenario", "host_cache_policy")
VERIFY_MATCH = tuple(k for k in MATCH if k != "verify") + (
    "campaign_id", "backend", "host_id", "config_id", "build_id", "build_flavor", "guest_kernel_release",
    "guest_kernel_sha256", "workloads", "storage", "memory_limits", "effective", "body_direct_io",
    "durable_flush", "expected_rollouts", "feedback_policy")
METRICS = ("elapsed_ns", "memory_peak_bytes", "memory_gib_seconds", "completed_rollouts",
           "last_terminal_ns", "equivalent_per_hour", "verified_success_per_hour",
           "host_cpu_usec", "major_faults", "rbytes", "wbytes", "tool_wall_ns", "lifecycle_ns",
           "start_request_ns", "start_ready_ns", "commit_ns", "executable_ready_ns", "verify_ns")


def is_ablation(row):
    return row.get("backend") in (DROP, STATIC) or any(
        key in row for key in ("variant", "host_cache_policy", "guest_cache_policy", "batch"))


def policy_error(row):
    """Validate the requested A settings against the observed backend, including standalone receipts."""
    effective = row.get("effective") or {}
    configured = any(k in row for k in A_DEFAULTS)
    if configured and any(type(row.get(k)) is not bool for k in A_DEFAULTS):
        return "missing or invalid A settings"
    backend = row.get("backend")
    fair = row.get("fair", False)
    if is_ablation(row):
        direct = fair or (backend == A and row.get("a_direct_io") is True)
        if (backend not in VARIANTS.values() or not row.get("batch") or not row.get("scenario")
                or any(row.get(k) != v for k, v in ablation_policy(backend, lower_direct=direct, fair=fair).items())
                or row.get("a_damon") is not True or row.get("a_direct_io") is not direct):
            return "missing or different ablation identity or cache policy"
        if (row.get("pre_run_backing_resident_bytes") != 0 or not row.get("prepared_cache_key")
                or row.get("require_prepared") is not True):
            return "unconfirmed zero-residency preparation"
        profile = get_profile(backend, a_direct_io=direct, fair=fair)
        service_env = dict(profile["env"], IDAX_IMAGE_GC="on") if backend in (STATIC, C) else {}
        server = row.get("evidence", {}).get("services", {}).get("server", {})
        if (row.get("backend_profile") != profile or server.get("env") != service_env
                or effective.get("ksm") is not False):
            return "wrong ablation profile or observed service environment"
    if backend in (A, DROP):
        if not configured:
            # Historical receipts predate both switches and per-layer readbacks.
            if "lower_direct_io" in effective or "upper_direct_io" in effective:
                return "missing A settings"
            return None
        if (row.get("body_direct_io") is not fair
                or ("body_direct_io" in effective and effective["body_direct_io"] is not fair)
                or effective.get("lower_direct_io") is not row["a_direct_io"]
                or effective.get("upper_direct_io") is not fair
                or effective.get("damon") is not row["a_damon"]):
            return "A lower, upper or DAMON readback differs from the requested settings"
    if backend in (C, STATIC):
        if (row.get("body_direct_io") is not True or row.get("durable_flush") is not True
                or any(k in effective and effective[k] is not True
                       for k in ("lower_direct_io", "upper_direct_io", "body_direct_io", "durable_flush"))):
            return "C requires direct I/O and durable FLUSH"
        if configured and (effective.get("damon") is not fair or
                           any(effective.get(key) is not True for key in ("lower_direct_io", "upper_direct_io"))):
            return "C lower, upper or DAMON readback differs from the integrated settings"
        guests = row.get("guest_capabilities", [])
        if any(key in guest for guest in guests for key in GUEST_LIMITS):
            if any(guest.get(key) != expected for guest in guests for key, (_, expected) in GUEST_LIMITS.items()):
                return "missing or different integrated guest limits"
    return None


def replay_ok(row):
    return (row.get("status") == "PASS" and row.get("replay_equivalent") is True and
            row.get("infra_status") == "ok" and not row.get("receipt_error") and not policy_error(row) and
            type(row.get("expected_rollouts")) is int and
            row.get("service_cleanup", {}).get("verified") is True and
            row.get("expected_rollouts") == row.get("completed_rollouts") and
            (not row.get("verify") or row.get("expected_rollouts") == row.get("verified_rollouts")))


def live_receipt(row):
    """Check actual terminal results and deferred verifiers before joining two runs."""
    cleanup = row.get("service_cleanup", {})
    n, verify = row["expected_rollouts"], row.get("verify")
    if (n <= 0 or type(verify) is not bool or row.get("cleanup_errors") or row.get("first_difference")
            or any(cleanup.get(k) != [] for k in ("processes", "ublk", "source_fds", "unexpected_vms", "errors"))
            or cleanup.get("mounts") or cleanup.get("unreleased_snapshot_count")
            or cleanup.get("unreleased_sandbox_handles") or cleanup.get("credentials_removed") is False
            or not all(row.get(k) for k in ("run_id", "campaign_id", "campaign_identity", "events_sha256",
                                             "workloads", "resources", "host_id", "build_id", "config_id",
                                             "round", "monitor_profile", "guest_kernel_release", "effective"))):
        return False

    def branch(item):
        return item.get("campaign_id"), item.get("group_id"), item.get("branch_id")

    samples = [t for t in row.get("terminal", []) if t.get("sample")]
    if (len(samples) != n or len({branch(t) for t in samples}) != n
            or any(not (t.get("group_id") and t.get("branch_id") and t.get("terminal_reason")) for t in samples)):
        return False
    events = row.get("events", [])
    if any(e.get("status") != "PASS" or not e.get("event_id") or not e.get("kind") for e in events):
        return False
    waits = [e.get("requested_ns") for e in events if e["kind"] == "MODEL_WAIT"]
    if (not waits or any(type(w) is not int or w < 0 for w in waits)
            or sum(waits) != row.get("timing", {}).get("wait_requested_ns")):
        return False
    checks = {}
    for e in events:
        if e["kind"] != "VERIFY":
            continue
        if branch(e) in checks:
            return False
        checks[branch(e)] = e
    for t in samples:
        check, score = checks.get(branch(t), {}), t.get("task_reward")
        if verify:
            if type(score) is not int or score not in (0, 1) or check.get("task_reward") != score:
                return False
        elif score is not None or check.get("verification") != "deferred" or "task_reward" in check:
            return False
    return (row.get("verified_rollouts") == (n if verify else 0) and
            row.get("successful_rollouts") == sum(t.get("task_reward") == 1 for t in samples))


def verification_key(row):
    # Match requested waits, never the actual scheduler jitter. Terminal order may vary.
    waits = [(e.get("campaign_id"), e["event_id"], e.get("requested_ns"))
             for e in row["events"] if e["kind"] == "MODEL_WAIT"]
    terminals = sorted((t.get("campaign_id", ""), t["group_id"], t["branch_id"], t["terminal_reason"])
                       for t in row["terminal"] if t.get("sample"))
    return json.dumps([[row.get(k) for k in VERIFY_MATCH], waits, terminals], sort_keys=True)


def verification_index(records):
    """Only a unique successful light verification can cover a separate timing run."""
    runs = {}
    for row in records:
        if (row.get("trace_version") == 2 and row.get("source_split") == "live_llm" and row.get("verify")
                and row.get("monitor_profile") == "light" and row.get("think_time") == "recorded"
                and replay_ok(row) and live_receipt(row)):
            key = verification_key(row)
            runs[key] = row["run_id"] if key not in runs else None
    return runs


def verification_run(row, index=None):
    if not replay_ok(row) or not live_receipt(row):
        return None
    if row["verify"]:
        return row["run_id"]
    if index and row["monitor_profile"] == "light" and row.get("think_time") == "recorded":
        other = index.get(verification_key(row))
        if other != row["run_id"]:
            return other
    return None


def eligible(row, index=None):
    if row.get("source_split") == "live_llm":
        return verification_run(row, index) is not None
    return row.get("source_split") == "fixture" and replay_ok(row)


def mismatch(left, right, scope, index=None):
    missing = (None, "", "unknown", "unsupported")
    backends = left.get("backend"), right.get("backend")
    strict = is_ablation(left) or is_ablation(right)
    if strict:
        if (not is_ablation(left) or not is_ablation(right) or backends not in ABLATION_PAIRS
                or scope != ABLATION_PAIRS[backends] or any(left.get(k) != right.get(k) for k in MATCH)):
            return "incompatible ablation comparison"
        if (left.get("cold") is not False or left.get("cache_enabled") is not False
                or left.get("source_split") != "live_llm" or left.get("verify") is not True
                or left.get("monitor_profile") != "light" or left.get("think_time") != "zero"
                or left.get("checkpoint_pause_ns") != 100_000_000 or left.get("expected_rollouts") != 4
                or any(r.get("timing", {}).get("wait_actual_ns") != 0 for r in (left, right))):
            return "inconsistent ablation measurement settings"
        if scope in ("guest-drop", "incremental"):
            if any(left.get(k) != right.get(k) for k in ("build_id", "guest_kernel_sha256", "guest_kernel_release")):
                return "different builds for same-stack ablation"
            if (left.get("prepared_cache_key") == right.get("prepared_cache_key")) != (scope == "guest-drop"):
                return "unexpected prepared image reuse"
    elif scope != "system" or backends != MAIN_BACKENDS:
        return "expected an A to C system comparison"
    if any(left.get(k) is not right.get(k) for k in A_DEFAULTS):
        return "different A settings"
    error = policy_error(left) or policy_error(right)
    if error:
        return error
    if not eligible(left, index) or not eligible(right, index):
        return "unverified replay, missing or ambiguous terminal verification, or cleanup failure"
    for key in ("events_sha256", "campaign_identity", "build_id", "host_id", "guest_kernel_release",
                "resources", "run_id", "config_id", "expected_rollouts", "monitor_profile"):
        if any(r.get(key) in missing for r in (left, right)):
            return "missing " + key
    if not left.get("workloads") or left["workloads"] != right.get("workloads"):
        return "missing or different task images or inputs"
    if left["expected_rollouts"] != right["expected_rollouts"]:
        return "different sample counts"
    if left["host_id"] != right["host_id"]:
        return "different hosts"
    if left.get("storage") != right.get("storage"):
        return "missing or different runtime and image cache devices"
    if left.get("require_prepared") or right.get("require_prepared"):
        for row in (left, right):
            if not all(row.get(k) is True for k in ("require_prepared", "image_cache_reused", "prepared_cache_verified")):
                return "unconfirmed prepared image reuse"
            storage = row.get("storage") or {}
            if not all((storage.get(k) or {}).get("device") for k in ("runtime", "image_cache")):
                return "missing storage device"
    if left.get("source_split") == "live_llm" and (left["run_id"] == right["run_id"] or
            left["campaign_id"] != right["campaign_id"] or left.get("feedback_policy") != right.get("feedback_policy")
            or left["timing"]["wait_requested_ns"] != right["timing"]["wait_requested_ns"]):
        return "inconsistent campaign, wait or run identity"
    if left.get("memory_cap_gib") is not None:
        limits = {"memory.max": str(left["memory_cap_gib"] * 1024**3), "memory.swap.max": "0"}
        if any(r.get("memory_limits") != limits for r in (left, right)):
            return "memory limits were not confirmed"
    if left.get("source_split") == "live_llm":
        def schedule(row):
            # Event IDs refer to the shared frozen trace. Independent branches
            # may finish in either order. Wall times must remain free to vary.
            return sorted((e.get("campaign_id", ""), e["event_id"], e["kind"], e.get("group_id"),
                           e.get("branch_id"), e.get("turn_id"), e.get("requested_ns"),
                           None if strict else e.get("task_reward"))
                          for e in row["events"])
        if schedule(left) != schedule(right):
            return "different event, per-turn wait or verifier result"
    return None


def value(row, metric):
    if metric == "host_cpu_usec":
        cpu = row.get("host_total_cpu") or {}
        return cpu.get("usage_usec") if cpu.get("complete") else None
    if metric in ("rbytes", "wbytes"):
        return (row.get("io_delta") or {}).get(metric)
    if metric in ("tool_wall_ns", "lifecycle_ns"):
        return row.get("timing", {}).get(metric)
    if metric in ("start_ready_ns", "verify_ns"):
        times = row.get("timing", {}).get("by_kind_ns", {})
        if metric == "verify_ns":
            return times.get("VERIFY") if row.get("verify") else None
        starts = [e for e in row.get("events", []) if e["kind"] == "START"]
        if starts and "START" in times:
            return times["START"] - sum(e.get("vm_queue_ns", 0) for e in starts)
        return None
    if metric in ("start_request_ns", "commit_ns", "executable_ready_ns"):
        observations = [r[metric] for r in row.get("lifecycle", []) if r.get(metric) is not None]
        return sum(observations) if observations else None
    if metric in ("equivalent_per_hour", "verified_success_per_hour"):
        elapsed = row.get("elapsed_ns")
        if not elapsed:
            return None
        if metric == "verified_success_per_hour" and not row.get("verified_rollouts"):
            return None
        count = row.get("completed_rollouts" if metric == "equivalent_per_hour" else "successful_rollouts")
        return count * 3600e9 / elapsed if count is not None else None
    return row.get(metric)


def _comparisons(members, index, runs):
    """A four-way block is usable only when all four settings passed the same round."""
    if any(is_ablation(row) for rows in members.values() for row in rows):
        if set(members) != set(VARIANTS.values()):
            return
        selected = {}
        reason = None
        for backend, rows in members.items():
            # A failed attempt remains in the journal. Only its successful retry counts.
            accepted = [r for r in rows if r.get("status") == "PASS"]
            if len(accepted) != 1:
                reason = "missing or duplicate ablation repeat"
            selected[backend] = (accepted or rows)[-1]
            if any(runs[row.get("run_id")] != 1 for row in rows):
                reason = "missing or duplicate ablation run ID"
        for (reference, target), scope in ABLATION_PAIRS.items():
            reason = reason or mismatch(selected[reference], selected[target], scope, index)
        for (reference, target), scope in ABLATION_PAIRS.items():
            yield selected[reference], selected[target], scope, reason
        return

    if not members[A] or not members[C]:
        return
    for host in dict.fromkeys(r.get("host_id") for r in members[C]):
        targets = [r for r in members[C] if r.get("host_id") == host]
        refs = [r for r in members[A] if r.get("host_id") == host] or members[A]
        chosen = [[r for r in rows if eligible(r, index)] or rows for rows in (refs, targets)]
        left, right = [rows[-1] for rows in chosen]
        reason = mismatch(left, right, "system", index)
        if any(len(rows) > 1 for rows in chosen):
            reason = "ambiguous duplicate repeat"
        yield left, right, "system", reason


def paired_rows(records, index=None):
    records = list(records)
    if index is None:
        index = verification_index(records)
    runs = Counter(r["run_id"] for r in records if r.get("run_id"))
    groups = defaultdict(lambda: defaultdict(list))
    for row in records:
        if row.get("trace_version") != 2 or row.get("backend") not in VARIANTS.values():
            continue
        key = json.dumps([row.get(k) for k in MATCH], sort_keys=True)
        groups[key][row["backend"]].append(row)
    pairs = []
    for members in groups.values():
        for left, right, scope, reason in _comparisons(members, index, runs):
            header = dict(scope=scope, reference=left["backend"], target=right["backend"],
                          reference_host=left.get("host_id"),
                          target_host=right.get("host_id"), reference_run=left.get("run_id"),
                          target_run=right.get("run_id"), reference_build=left.get("build_id"),
                          target_build=right.get("build_id"),
                          reference_lower_direct_io=left.get("effective", {}).get("lower_direct_io"),
                          reference_upper_direct_io=left.get("effective", {}).get("upper_direct_io"),
                          reference_damon=left.get("effective", {}).get("damon"),
                          target_body_direct_io=right.get("body_direct_io"),
                          target_durable_flush=right.get("durable_flush"),
                          reference_storage=left.get("storage"), target_storage=right.get("storage"),
                          **{k: left.get(k) for k in MATCH})
            if left.get("source_split") == "live_llm":
                header.update(reference_verification_run=verification_run(left, index),
                              target_verification_run=verification_run(right, index))
            if reason:
                pairs.append(dict(header, status="EXCLUDED", reason=reason))
                continue
            if left["monitor_profile"] == "off":
                continue
            metrics = METRICS if left["monitor_profile"] == "light" else ("total_host_pfn_bytes",)
            for metric in metrics:
                if metric == "total_host_pfn_bytes":
                    # Compare the same measured phase, never assume two maxima coincide.
                    def phases(row):
                        return {(o["group_id"], o["branch_id"], o["generation"],
                                 re.sub(r"-[0-9]{6}$", "", o["label"])):
                                o.get("calibration", {}) for o in row.get("monitor_records", [])
                                if all(o.get(k) is not None for k in ("group_id", "branch_id", "generation", "label"))}
                    a, b = phases(left), phases(right)
                    points = []
                    for k in sorted(a.keys() & b.keys()):
                        x, y = a[k], b[k]
                        live = x.get("live_vm_count")
                        if (type(live) is not int or live != y.get("live_vm_count") or
                                x.get("scope") != y.get("scope") or x.get("status") != y.get("status")):
                            pairs.append(dict(header, status="EXCLUDED", phase=str(k), metric=metric,
                                              reason="incompatible PFN coverage or live VM counts"))
                            continue
                        points.append((str(k), x.get(metric), y.get(metric), live))
                else:
                    points = [(None, value(left, metric), value(right, metric), None)]
                for phase, x, y, live in points:
                    if any(type(n) not in (int, float) for n in (x, y)):
                        continue
                    pairs.append(dict(header, status="PAIRED", phase=phase, metric=metric, live_vm_count=live,
                                      higher_is_better=metric.endswith("per_hour") or metric == "completed_rollouts",
                                      before=x, after=y, difference=y-x,
                                      percent_change=100*(y/x-1) if x else None))
    return pairs
