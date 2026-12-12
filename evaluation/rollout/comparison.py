"""Pair accepted repeats within their measurement scope. Missing evidence stays missing."""
from collections import defaultdict
import json
import re

from .backends import GUEST_LIMITS, MAIN_BACKENDS

A, B, C = MAIN_BACKENDS
DIRECTIONS = ((A, C, "system"), (A, B, "integration"), (B, C, "same_stack"))
MATCH = ("campaign_identity", "events_sha256", "source_split", "workload", "rollout", "resources", "think_time",
         "cold", "monitor_profile", "round", "verify", "cache_enabled", "cache_control_id", "memory_cap_gib")
VERIFY_MATCH = tuple(k for k in MATCH if k != "verify") + (
    "campaign_id", "backend", "host_id", "config_id", "build_id", "build_flavor", "guest_kernel_release",
    "guest_kernel_sha256", "workloads", "storage", "memory_limits", "effective", "body_direct_io",
    "durable_flush", "expected_rollouts", "feedback_policy")
METRICS = ("elapsed_ns", "memory_peak_bytes", "memory_gib_seconds", "completed_rollouts",
           "last_terminal_ns", "equivalent_per_hour", "verified_success_per_hour",
           "host_cpu_usec", "major_faults", "rbytes", "wbytes", "tool_wall_ns", "lifecycle_ns",
           "commit_ns", "executable_ready_ns")


def replay_ok(row):
    return (row.get("status") == "PASS" and row.get("replay_equivalent") is True and
            row.get("infra_status") == "ok" and not row.get("receipt_error") and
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
    if any(r.get("effective", {}).get("resident_reads") for r in (left, right)):
        return "resident reads are outside the main comparison"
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
    if left.get("source_split") == "live_llm" and (left["run_id"] == right["run_id"] or
            left["campaign_id"] != right["campaign_id"] or left.get("feedback_policy") != right.get("feedback_policy")
            or left["timing"]["wait_requested_ns"] != right["timing"]["wait_requested_ns"]):
        return "inconsistent campaign, wait or run identity"
    if left.get("memory_cap_gib") is not None:
        limits = {"memory.max": str(left["memory_cap_gib"] * 1024**3), "memory.swap.max": "0"}
        if any(r.get("memory_limits") != limits for r in (left, right)):
            return "memory limits were not confirmed"
    if scope in ("integration", "same_stack") and left["host_id"] != right["host_id"]:
        return "different hosts"
    if left["host_id"] == right["host_id"] and left.get("storage") != right.get("storage"):
        return "missing or different runtime and image cache devices"
    if scope == "same_stack":
        # Keep historical pairs without these probes readable. Once reported,
        # both systems must supply a complete, consistent readback for every VM.
        guests = [row.get("guest_capabilities", []) for row in (left, right)]
        if any(key in guest for group in guests for guest in group for key in GUEST_LIMITS):
            if not all(guests) or any(guest.get(key) != expected for group in guests
                                      for guest in group for key, (_, expected) in GUEST_LIMITS.items()):
                return "missing or different integrated guest limits"
        for key in ("build_id", "guest_kernel_release", "body_direct_io", "durable_flush"):
            if left.get(key) in missing or left.get(key) != right.get(key):
                return "missing or different " + key
        if left["body_direct_io"] is not True or left["durable_flush"] is not True:
            return "direct I/O and durable FLUSH are required"
        for key in ("ksm", "damon", "free_page_reporting", "vmm_direct", "vmm_cache", "envd",
                    "allow_internet_access"):
            values = [r.get("effective", {}).get(key) for r in (left, right)]
            if values[0] in missing or values[0] != values[1]:
                return "missing or different " + key
    return None


def value(row, metric):
    if metric == "host_cpu_usec":
        cpu = row.get("host_total_cpu") or {}
        return cpu.get("usage_usec") if cpu.get("complete") else None
    if metric in ("rbytes", "wbytes"):
        return row.get("io_delta", {}).get(metric)
    if metric in ("tool_wall_ns", "lifecycle_ns"):
        return row.get("timing", {}).get(metric)
    if metric in ("commit_ns", "executable_ready_ns"):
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


def paired_rows(records, index=None):
    if index is None:
        index = verification_index(records)
    groups = defaultdict(lambda: defaultdict(list))
    for row in records:
        if row.get("trace_version") != 2:
            continue
        key = json.dumps([row.get(k) for k in MATCH], sort_keys=True)
        groups[key][row["backend"]].append(row)
    pairs = []
    for members in groups.values():
        for src, dst, scope in DIRECTIONS:
            if not members[src] or not members[dst]:
                continue
            for host in dict.fromkeys(r.get("host_id") for r in members[dst]):
                targets = [r for r in members[dst] if r.get("host_id") == host]
                refs = [r for r in members[src] if r.get("host_id") == host]
                if not refs:
                    refs = members[src]
                # A retained failed attempt isn't another independent repeat.
                chosen = [[r for r in rows if eligible(r, index)] or rows for rows in (refs, targets)]
                left, right = [rows[-1] for rows in chosen]
                reason = mismatch(left, right, scope, index)
                if any(len(rows) > 1 for rows in chosen):
                    reason = "ambiguous duplicate repeat"
                header = dict(scope=scope, reference=src, target=dst, reference_host=left.get("host_id"),
                              target_host=right.get("host_id"), reference_run=left.get("run_id"),
                              target_run=right.get("run_id"), reference_build=left.get("build_id"),
                              target_build=right.get("build_id"),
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
