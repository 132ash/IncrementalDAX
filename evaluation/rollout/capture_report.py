"""Compare one sealed upstream capture with offline ASB matrices. Never run a model or VM."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import fmean

from .backends import A_DEFAULTS, MAIN_BACKENDS
from .comparison import paired_rows, policy_error, value
from .events import check, execution_matches, feedback_bytes, identity, load_campaign, wait_components
from .matrix import validate_receipt
from .replay import wait_ns


def fields(row, names):
    return {k: row.get(k) for k in names.split()}


def key(row):
    return row["group_id"], row["branch_id"]


def concurrency(intervals, elapsed):
    """Half-open intervals in the controller clock. Simultaneous changes are atomic."""
    if elapsed is None or intervals is None:
        return None
    delta = Counter()
    for start, end in intervals:
        check(0 <= start <= end <= elapsed, "interval outside measurement")
        delta[start] += 1
        delta[end] -= 1
    curve, live, held = [], 0, 0
    for t, change in sorted(delta.items()):
        if change:
            live += change
            held -= t * change
            curve.append([t, live])
    return dict(changes_ns=curve, peak=max((n for _, n in curve), default=0),
                mean=held / elapsed if elapsed else None)


def timing(rows, elapsed, intervals):
    by_kind = Counter()
    groups = defaultdict(dict)
    for row in rows:
        by_kind[row["kind"]] += row["end_ns"] - row["start_ns"]
        if row.get("status", "PASS") == "PASS":
            group = groups[row["group_id"]]
            t = row["end_ns"]
            if row["kind"] == "ARRIVE":
                group["first_arrival_ns"] = min(t, group.get("first_arrival_ns", t))
            if row["kind"] == "TERMINAL":
                group["last_terminal_ns"] = max(t, group.get("last_terminal_ns", t))
    for group in groups.values():
        if "first_arrival_ns" in group and "last_terminal_ns" in group:
            group["duration_ns"] = group["last_terminal_ns"] - group["first_arrival_ns"]
    peaks = {}
    for kind in ("MODEL_WAIT", "TOOL", "VERIFY", "FORK"):
        active = [(r["start_ns"], r["end_ns"]) for r in rows if r["kind"] == kind]
        if elapsed is not None:
            peaks[kind] = concurrency(active, elapsed)["peak"]
    return dict(elapsed_ns=elapsed, cumulative_ns=by_kind, groups=groups, peak_by_kind=peaks,
                allocation_to_retire=concurrency(intervals, elapsed))


def model_stats(events, measurement):
    waits = [e["payload"] for e in events if e["kind"] == "MODEL_WAIT"]
    components = Counter()
    for p in waits:
        parts = wait_components(p)
        if p.get("source") == "fixed_reply":
            parts["simulated_ns"] = parts.pop("processing_ns")
        components.update(parts)
    attempts = [a for p in waits for a in p["attempts"]]
    completions = [p["usage"]["completion_tokens"] for p in waits if "completion_tokens" in (p.get("usage") or {})]
    check(len(attempts) == measurement["requests"], "request count differs from capture")
    return dict(fields(measurement, "reported_tokens requests_with_usage estimated_cost_usd"),
                peak_completion_tokens=max(completions, default=None),
                finish_reasons=Counter(p["finish_reason"] for p in waits if "finish_reason" in p),
                admission_stops=Counter(p.get("admission", {}).get("limit", p["finish_reason"])
                                        for p in waits if p.get("finish_reason") in
                                        ("budget_exhausted", "context_limit")),
                decisions=len(waits), observed_wait_ns=sum(p["observed_wait_ns"] for p in waits),
                wait_components=components, requests=len(attempts),
                retries=sum(max(0, len(p["attempts"])-1) for p in waits),
                unknown_usage_attempts=sum(bool(a.get("usage_unknown")) for a in attempts),
                request_status=Counter(str(a.get("status", "unknown")) for a in attempts),
                inflight=concurrency([(a["start_ns"], a["end_ns"]) for a in attempts], measurement["elapsed_ns"]))


def strategy_coverage(strategy, events):
    """Summarize one group's actual work. A verified zero is still a graded sample."""
    by_kind = defaultdict(list)
    for event in events:
        by_kind[event["kind"]].append(event)
    terminals = by_kind["TERMINAL"]
    samples = {e["branch_id"] for e in terminals if e["payload"].get("sample", True)}
    rewards = [e["payload"]["task_reward"] for e in by_kind["VERIFY"]
               if e["branch_id"] in samples and e["payload"]["task_reward"] is not None]
    scores = Counter(e["payload"].get("source") for e in by_kind["SCORE"])
    selections = Counter(e["payload"].get("rule") for e in by_kind["SELECT"])
    # A refused first decision can still produce a valid grade for the initial VM.
    # It provides no evidence of a sampled continuation on this branch.
    admitted = {e["branch_id"] for e in by_kind["MODEL_WAIT"] if e["payload"].get("attempts")}
    refused = {e["branch_id"] for e in by_kind["MODEL_WAIT"] if e["payload"].get("admission")}
    skipped = sorted((samples & refused) - admitted)
    gaps = []
    if not samples:
        gaps.append("no_samples")
    elif len(rewards) != len(samples):
        gaps.append("unverified_samples")
    if skipped:
        gaps.append("admission_without_request")
    if not by_kind["TOOL"]:
        gaps.append("no_tools")
    if strategy in ("setup-prefix", "branch-uniform", "bpo", "oracle-tvcache", "beam-search", "mcts") and not by_kind["FORK"]:
        gaps.append("no_fork")
    if strategy in ("beam-search", "mcts") and not scores["stage_probe"]:
        gaps.append("no_stage_probe")
    if strategy == "beam-search" and not selections["top-b"]:
        gaps.append("no_beam_selection")
    if strategy == "mcts":
        expansions = len(by_kind["START"]) + len(by_kind["FORK"])
        if selections["uct"] != expansions:
            gaps.append("incomplete_uct_selection")
        if scores["backpropagation"] != expansions:
            gaps.append("incomplete_backpropagation")
    return dict(covered=not gaps, gaps=gaps, refused_before_request=skipped,
                tools=len(by_kind["TOOL"]), starts=len(by_kind["START"]),
                snapshots=sum(e["payload"]["purpose"] == "rollout" for e in by_kind["SNAPSHOT"]),
                forks=len(by_kind["FORK"]), fork_points=len({e["payload"]["checkpoint_id"] for e in by_kind["FORK"]}),
                pruned=len(by_kind["PRUNE"]), setup_probes=scores["setup_probe"], stage_probes=scores["stage_probe"],
                beam_selections=selections["top-b"], uct_selections=selections["uct"],
                backpropagations=scores["backpropagation"], verifications=len(by_kind["VERIFY"]),
                verified_samples=len(rewards), successful_samples=sum(rewards),
                terminal_reasons=Counter(e["payload"]["terminal_reason"] for e in terminals))


def capture_summary(meta, events, measurement):
    for name, field in (("backend", "backend"), ("build_id", "build_id"), ("config_id", "sampling_config_id"),
                        ("workload", "task_id"), ("host_id", "host_id"), ("branch_type", "strategy")):
        check(measurement[name] == meta[field], "different capture " + name)
    if "sampling_a_settings" in meta:
        check(all(measurement.get(k) is meta["sampling_a_settings"][k] for k in A_DEFAULTS),
              "different capture A settings")
        # Live sampling has no ablation variant. The actual upstream profile
        # records whether both Direct I/O switches were requested.
        settings = measurement.get("backend_profile", {})
        if settings.get("fair"):
            check(all(settings.get(k) is True for k in ("upper_direct_io", "lower_direct_io", "damon")),
                  "inconsistent upstream sampling profile")
            measurement = dict(measurement, fair=True)
        error = policy_error(measurement)
        if error:
            raise ValueError(error)
    terminals = {(t["group"], t["branch"]): t for t in measurement["terminals"]}
    check(len(terminals) == len(measurement["terminals"]), "duplicate capture terminal")
    groups, paths, group_events = {}, defaultdict(list), defaultdict(list)
    starts, intervals, verified = {}, [], set()
    for e in events:
        g, b = key(e)
        group_events[g].append(e)
        kind, p = e["kind"], e["payload"]
        branches = groups.setdefault(g, {"branches": {}})["branches"]
        branch = branches.setdefault(b, dict(tools=0, observed_wait_ns=0, sample=False, task_reward=None))
        if kind == "ARRIVE" and "reference" in p:
            branch["reference"] = p["reference"]
        elif kind in ("START", "FORK"):
            starts[g, b] = e["start_ns"]
            branch.update(fields(p, "parent_branch_id checkpoint_id"))
        elif kind == "RETIRE":
            intervals.append((starts[g, b], e["end_ns"]))
        elif kind == "MODEL_WAIT":
            branch["observed_wait_ns"] += p["observed_wait_ns"]
            if p.get("finish_reason") in ("length", "context_limit", "budget_exhausted"):
                stop = dict(event_id=e["event_id"], turn_id=e["turn_id"], reason=p["finish_reason"],
                            attempts=len(p["attempts"]))
                if p.get("usage"):
                    stop.update(fields(p["usage"], "prompt_tokens completion_tokens reasoning_tokens"))
                if "admission" in p:
                    stop["admission"] = fields(p["admission"], "limit requested remaining")
                if "request_budget" in p:
                    stop["request_budget"] = {k: v for k, v in p["request_budget"].items()
                                              if type(v) in (int, float)}
                branch["model_stop"] = stop
        elif kind == "TOOL":
            branch["tools"] += 1
        elif kind == "TERMINAL":
            check((g, b) in terminals, "missing capture terminal")
            t = terminals.pop((g, b))
            check(t["terminal_reason"] == p["terminal_reason"], "different capture terminal")
            branch.update(fields(t, "terminal_reason task_reward infra_status"), sample=p.get("sample", True))
            if branch["sample"]:
                paths[g].append(t["path_id"])
        elif kind == "VERIFY":
            check(branch["task_reward"] == p["task_reward"], "different capture reward")
            if "verifier" in p:
                branch["verifier"] = p["verifier"]
            verified.add((g, b))
        elif kind == "PRUNE":
            branch["pruned"] = True
    check(not terminals and sum(map(len, paths.values())) == measurement["samples"], "different capture samples")
    for g, group in groups.items():
        check(all(t["task_reward"] is None or (g, b) in verified for b, t in group["branches"].items()),
              "capture reward without verifier")
        ids = paths[g]
        group.update(coverage=strategy_coverage(meta["strategy"], group_events[g]),
                     samples=len(ids), distinct_paths=len(set(ids)),
                     duplicate_fraction=1-len(set(ids))/len(ids) if ids else None)
    return dict(fields(measurement, "status samples distinct_paths successes verified_failures unverified "
                                    "infra_failures zero_variance_groups setup_not_covered"),
                strategy_covered=bool(groups) and all(group["coverage"]["covered"] for group in groups.values()),
                cleanup_verified=measurement.get("service_cleanup", {}).get("verified"),
                max_tool_output_bytes=meta["budgets"].get("max_tool_output_bytes", 4096),
                timing=timing(events, measurement["elapsed_ns"], intervals), groups=groups,
                model=model_stats(events, measurement))


def normalized(p, row, different, policy, limit):
    """Require both the frozen declaration and the replay's independent match."""
    names = p.get("normalized_fields")
    expected, observed = p["expected"], row.get("observed", {})
    if not (policy == "shell-v1" and row.get("status") == "PASS" and row.get("strict_match") is False
            and row.get("semantic_match") is True and names and names == row.get("normalized_fields")
            and row.get("feedback_id") and p.get("feedback_id") and expected.keys() <= observed.keys()
            and "model_feedback" in different and {"stdout_visible", "stderr_visible"}.intersection(different)
            and p.get("semantic_feedback_id") and p["semantic_feedback_id"] == row.get("semantic_feedback_id")):
        return False
    allowed = {"model_feedback", "stdout_visible", "stderr_visible"}
    header = len(feedback_bytes(dict(exit_code=expected["exit_code"], stdout="", stderr="")))
    clipped = any(x.get("stdout_truncated") or x.get("stderr_truncated") or
                  header + x["stdout_bytes"] + x["stderr_bytes"] > limit for x in (expected, observed))
    if clipped:
        return names == ["ls_mtime"] and set(different) <= allowed
    return set(different) <= allowed | {"stdout_bytes", "stderr_bytes"}


def compare_event(e, row, terminal, mode, policy="strict", limit=4096, tool_check="output"):
    """Keep identifiers and differing fields only. Commands and raw failures stay private."""
    kind, p = e["kind"], e["payload"]
    out = dict(fields(e, "event_id kind turn_id"), status=row.get("status", "MISSING"))
    if "cause" in row:
        out["cause"] = row["cause"]
    for name in ("verifier", "feedback_change", "rpc_phase", "shell_diagnostics"):
        if name in row:
            out[name] = row[name]
    if out["status"] in ("BLOCKED", "ERROR", "MISSING"):
        return out
    different = []
    if kind == "TOOL":
        observed = row.get("observed", {})
        different = [k for k, v in p["expected"].items() if k not in observed or observed[k] != v]
        if row.get("feedback_id") != p.get("feedback_id"):
            different.append("model_feedback")
        out.update(expected_exit=p["expected"]["exit_code"], actual_exit=observed.get("exit_code"),
                   cache_hit=row.get("cache_hit", False), strict_match=not different,
                   semantic_match=not different)
        if tool_check == "execution":
            out["execution_match"] = execution_matches(p["expected"], observed)
            if out["execution_match"] and out["status"] == "PASS":
                if different:
                    out["different"] = different
                return out
        elif different and normalized(p, row, different, policy, limit):
            out.update(semantic_match=True, normalized_fields=p["normalized_fields"], different=different)
            return out
    elif kind == "MODEL_WAIT":
        out.update(fields(row, "requested_ns actual_ns wake_error_ns"), observed_wait_ns=p["observed_wait_ns"])
        if out["requested_ns"] != wait_ns(p, mode) or out["actual_ns"] is None:
            different.append("wait")
    elif kind == "TERMINAL":
        different = [k for k in ("terminal_reason", "sample") if terminal.get(k) != p.get(k, True)]
    elif kind in ("SCORE", "VERIFY"):
        field = "score" if kind == "SCORE" else "task_reward"
        actual = row.get(field, row.get("decision", {}).get(field))
        out.update(expected=p[field], actual=actual, executed="command" in p and actual is not None)
        if kind == "VERIFY" and actual is None:
            out["status"] = "UNVERIFIED"
        elif actual != p[field] or (kind == "VERIFY" and terminal.get(field) != actual):
            different.append(field)
    elif kind in ("PRUNE", "SELECT") and row.get("decision") != p:
        different.append("decision")
    if different:
        out.update(status="DIVERGED", different=different)
    return out


def compare_attempt(attempt, events, capture, policy="strict"):
    case, result = attempt["case"], attempt.get("result", {})
    if result.get("events") or attempt["status"] == "PASS":
        validate_receipt(case, result)
        check(attempt["status"] == result["status"], "different attempt status")
        check(result.get("feedback_policy", "strict") == policy, "different feedback policy")
    rows = result.get("events", [])
    actual = {r["event_id"]: r for r in rows}
    terminals = {key(t): t for t in result.get("terminal", [])}
    check(len(actual) == len(rows) and len(terminals) == len(result.get("terminal", [])), "duplicate replay row")
    tool_check = result.get("tool_check", "output")
    groups, snapshots, issues, corrections = {}, {}, [], []
    changed = []
    for e in events:
        g, b = key(e)
        t = terminals.get((g, b), {})
        original = capture["groups"][g]["branches"][b]
        branches = groups.setdefault(g, {"branches": {}})["branches"]
        branch = branches.setdefault(b, dict(fields(t, "terminal_reason task_reward"), sample=original["sample"],
                                             events=[], normalized_event_ids=[], first_difference=None,
                                             first_strict_difference=None))
        checkpoint = (g, e["payload"].get("checkpoint_id"))
        if e["kind"] == "FORK":
            # Inherit only the history committed by this snapshot, not the owner's later tools.
            prefix = snapshots[checkpoint]
            branch.update(fields(e["payload"], "parent_branch_id checkpoint_id"), **prefix)
            branch["normalized_event_ids"] = prefix["normalized_event_ids"].copy()
        row = actual.pop(e["event_id"], {})
        if row:
            check(key(row) == (g, b) and row["run_id"] == result["run_id"] and row["kind"] == e["kind"]
                  and row["turn_id"] == e["turn_id"], "foreign replay event")
        diff = compare_event(e, row, t, case["think_time"], policy, capture["max_tool_output_bytes"], tool_check)
        if diff.get("strict_match") is False:
            changed.append(e["event_id"])
        branch["events"].append(diff)
        if diff.get("different") or diff["status"] not in ("PASS", "UNVERIFIED"):
            issue = dict(diff, group_id=g, branch_id=b)
            entry = (row.get("end_ns", float("inf")), issue)
            branch["first_strict_difference"] = branch["first_strict_difference"] or issue
            if diff["status"] == "PASS":
                corrections.append(entry)
                if "normalized_fields" in diff:
                    branch["normalized_event_ids"].append(e["event_id"])
            else:
                issues.append(entry)
                branch["first_difference"] = branch["first_difference"] or issue
        if e["kind"] == "SNAPSHOT":
            snapshots[checkpoint] = dict(fields(branch, "first_difference first_strict_difference"),
                                         normalized_event_ids=branch["normalized_event_ids"].copy())
        elif e["kind"] == "RELEASE":
            del snapshots[checkpoint]
    check(not actual and terminals.keys() <= {key(e) for e in events if e["kind"] == "TERMINAL"},
          "unknown replay event or terminal")
    samples = []
    for group in groups.values():
        for branch in group["branches"].values():
            branch["replay_equivalent"] = branch["first_difference"] is None
            branch["strict_equivalent"] = branch["first_strict_difference"] is None
            if branch["sample"]:
                samples.append(branch)
                branch["verified"] = any(d["kind"] == "VERIFY" and d["status"] in ("PASS", "DIVERGED")
                                         and d.get("actual") is not None for d in branch["events"])
                branch["reproduced"] = branch["verified"] and branch["replay_equivalent"]
                branch["strict_reproduced"] = branch["verified"] and branch["strict_equivalent"]
    reproduced = sum(b["reproduced"] for b in samples)
    strict = sum(b["strict_reproduced"] for b in samples)
    first = min(issues, key=lambda pair: pair[0], default=(None, None))[1]
    first_strict = min(issues + corrections, key=lambda pair: pair[0], default=(None, None))[1]
    normalized_ids = [issue["event_id"] for _, issue in corrections if "normalized_fields" in issue]
    equivalent = result.get("replay_equivalent") and not issues
    strict_equivalent = equivalent and not corrections and result.get("strict_equivalent", True)
    intervals = [(v["start_ns"], v["end_ns"]) for v in result["vm_lifetimes"]] if "vm_lifetimes" in result else None
    stats = timing(rows, result.get("elapsed_ns"), intervals)
    stats.update(fields(result.get("timing", {}), "wait_requested_ns wait_actual_ns tool_wall_ns lifecycle_ns"))
    resources = {name: value(result, name) for name in
                 ("memory_peak_bytes", "memory_gib_seconds", "host_cpu_usec", "rbytes", "wbytes")}
    return dict(fields(case, "backend round case_id build_id config_id host_id think_time verify cache monitor_profile a_direct_io a_damon"),
                **fields(result, "run_id infra_status pre_run_backing_by_kind"), attempt=attempt["attempt"],
                **{k: result[k] for k in ("failure_phase", "failure_diagnostics") if k in result},
                feedback_policy=policy, strict_equivalent=strict_equivalent, replay_equivalent=equivalent,
                tool_check=tool_check, planned_tools=sum(e["kind"] == "TOOL" for e in events),
                returned_tools=sum(r["kind"] == "TOOL" and "observed" in r for r in rows),
                different_tool_ids=changed,
                normalized_event_ids=normalized_ids,
                normalization_receipt_consistent=(result["normalized_event_ids"] == normalized_ids
                                                   if "normalized_event_ids" in result else None),
                first_strict_difference=first_strict, strict_reproduced=strict,
                strict_reproduced_fraction=strict/len(samples) if samples else None,
                status=attempt["status"], cleanup_verified=result.get("service_cleanup", {}).get("verified"),
                timing=stats, host_resources=resources, groups=groups, first_difference=first,
                samples=len(samples), reproduced=reproduced,
                reproduced_fraction=reproduced/len(samples) if samples else None,
                unverified=sum(not b["verified"] for b in samples),
                verified_successes=sum(b["verified"] and b["task_reward"] == 1 for b in samples),
                verified_failures=sum(b["verified"] and b["task_reward"] == 0 for b in samples))


def system_comparison(meta, capture, state, attempts):
    """Summarize a complete counterbalanced block. Never select by task score."""
    def exclude(reason):
        return dict(status="EXCLUDED", reason=reason)

    if meta["source"] != "live_llm" or not capture["strategy_covered"]:
        return exclude("requires a live capture with observed strategy events")
    if not capture["cleanup_verified"] or capture["status"] != "PASS":
        return exclude("incomplete capture")
    if any(set(group["coverage"]["terminal_reasons"]) != {"stop"} for group in capture["groups"].values()):
        return exclude("capture truncated or stopped abnormally")
    if meta["strategy"] == "beam-search" and not meta.get("beam_schedule"):
        return exclude("legacy beam capture has no wave barriers")
    if state["status"] != "PASS" or len(attempts) != len(state["cases"]):
        return exclude("incomplete block or retries")
    records = []
    for raw, audit in zip(state["attempts"], attempts):
        c, r = raw["case"], raw["result"]
        if (not audit["replay_equivalent"] or audit["reproduced"] != capture["samples"]
                or audit["returned_tools"] != audit["planned_tools"]):
            return exclude("incomplete reproduction")
        if (not c.get("require_prepared") or c.get("cold") is not False or c["cache"] or
                not c["verify"] or c["think_time"] != "recorded" or c["monitor_profile"] != "light"):
            return exclude("requires prepared images, natural cache, recorded waits, light monitoring and verification")
        if (c["campaign_identity"] != identity(meta) or
                c["case_id"] != identity({k:v for k,v in c.items() if k != "case_id"})[:20]):
            return exclude("case identity differs")
        records.append(dict(c | r, source_split=c["source"], cache_enabled=c["cache"]))
    a, c = MAIN_BACKENDS
    order = [r["backend"] for r in records]
    forward = [a, c, c, a] * (len(records)//4)
    if not forward or order not in (forward, [c, a, a, c] * (len(records)//4)):
        return exclude("requires equal forward and reverse rounds")
    if any(row["round"] != i//2 + 1 or row.get("storage") != records[0].get("storage")
           for i, row in enumerate(records)):
        return exclude("round or device differs across repeats")
    if any(len({r[k] for r in records if r["backend"] == name}) != 1
           for k in ("config_id", "build_id") for name in (a, c)) or len({r["host_id"] for r in records}) != 1:
        return exclude("host or build changed between rounds")
    pairs = paired_rows(records)
    for pair in pairs:
        if pair["status"] != "PAIRED":
            return exclude(pair["reason"])
    rounds = len(records) // 2
    metrics = {}
    for metric in ("elapsed_ns", "memory_peak_bytes", "memory_gib_seconds", "host_cpu_usec",
                   "rbytes", "wbytes", "tool_wall_ns", "lifecycle_ns", "start_request_ns",
                   "start_ready_ns", "commit_ns", "executable_ready_ns", "verify_ns"):
        rows = [p for p in pairs if p["metric"] == metric]
        if len(rows) == rounds:
            metrics[metric] = {a: fmean(p["before"] for p in rows), c: fmean(p["after"] for p in rows)}
    if not all(k in metrics for k in ("elapsed_ns", "memory_peak_bytes", "memory_gib_seconds")):
        return exclude("incomplete paired timings or memory")
    metrics["rollouts_per_hour"] = {b: capture["samples"] * 3.6e12 / metrics["elapsed_ns"][b] for b in (a, c)}
    for row in metrics.values():
        row["change_percent"] = (row[c] / row[a] - 1) * 100 if row[a] else None
    return dict(status="PAIRED", order=order, rounds=rounds, samples_per_run=capture["samples"], metrics=metrics)


def report(directory, matrices):
    meta, events = load_campaign(directory / "frozen/campaign.json")
    policy = meta.get("feedback_policy", "strict")
    completed = [r for path in directory.glob("measurement*/result.json")
                 if (r := json.loads(path.read_bytes())).get("campaign") and r["status"] != "PAUSED"]
    check(len(completed) == 1, "require one completed sampling measurement")
    capture = capture_summary(meta, events, completed[0])
    runs = []
    for path in matrices:
        state = json.loads(path.read_bytes())
        check(state["context"]["campaign"] == meta, "different frozen campaign")
        cases = {c["case_id"]: c for c in state["cases"]}
        for c in cases.values():
            check(all(c[k] == meta[k] for k in ("events_sha256", "campaign_id", "source")), "different matrix case")
        attempts, missing = [], set(cases)
        for attempt in state["attempts"]:
            cid = attempt["case"]["case_id"]
            check(cases.get(cid) == attempt["case"], "foreign matrix attempt")
            missing.discard(cid)
            attempts.append(compare_attempt(attempt, events, capture, policy))
        runs.append(dict(status=state["status"], attempts=attempts,
                         system=system_comparison(meta, capture, state, attempts),
                         unattempted=[fields(cases[i], "case_id backend round") for i in sorted(missing)]))
    return dict(fields(meta, "source campaign_id task_id strategy events_sha256 build_id host_id sampling_config_id sampling_a_settings sampling_cold"),
                provider=fields(meta.get("provider_config", {}), "provider model thinking reasoning_effort "
                                "max_completion_tokens max_context_tokens"),
                limits=fields(meta["budgets"], "max_turns max_tools max_total_tokens max_cost_usd wall_seconds"),
                repo_guidance=meta.get("repo_guidance", False), complete_leaves=meta.get("complete_leaves", False),
                feedback_policy=policy, synthetic=meta["source"] == "fixture", capture=capture, matrices=runs)


def incomplete_report(directory):
    """Count intents and receipts without converting an interruption to a sample."""
    check(not (directory / "frozen/campaign.json").exists(), "use --matrix for a sealed capture")
    attempts = []
    for path in sorted(directory.glob("measurement*/result.json")):
        result = json.loads(path.read_bytes())
        attempts.append(dict(fields(result, "status failure_phase rollout_started"),
                             cleanup_verified=result.get("service_cleanup", {}).get("verified"),
                             shell_exit_reported="shell_exited" in str(result.get("error", "")),
                             failure_diagnostics=result.get("failure_diagnostics")))
    branches, interruptions = {}, []
    journal = directory / "journal.jsonl"
    check(journal.is_file() or attempts, "no journal or measurement")
    if journal.is_file():
        with journal.open("rb") as stream:
            for line in stream:
                row = json.loads(line)
                op = row["operation"]
                if op in ("clock_segment", "groups_committed"):
                    continue
                branch = branches.setdefault(row["branch"], dict(operations=Counter(), http=Counter()))
                branch["operations"][op] += 1
                if op == "request_returned":
                    branch["http"].update(str(a.get("status", "unknown")) for a in row["request"]["attempts"])
                if op.endswith("_indeterminate"):
                    interruptions.append({k: row[k] for k in (
                        "operation", "branch", "turn", "time_ns", "elapsed_ns", "timeout", "purpose",
                        "shell_diagnostics", "rpc_phase", "attempt_number", "request_budget", "error_type"
                    ) if k in row})
    for branch in branches.values():
        ops = branch["operations"]
        branch["without_receipt"] = {op: ops[op + "_intent"] - ops[op + "_returned"]
                                     for op in ("tool", "request")}
    return dict(sealed=False, measurements=attempts, branches=branches, interruptions=interruptions)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True, help="sampling/<task>/<campaign> directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--matrix", type=Path, action="append", help="repeat for separate matrices")
    mode.add_argument("--incomplete", action="store_true", help="inspect an unsealed attempt without scoring it")
    mode.add_argument("--summary", action="store_true", help="inspect frozen paths without replay or a matrix")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.summary:
        if args.output:
            parser.error("--summary writes to stdout")
        capture = report(args.capture, [])["capture"]
        summary = fields(capture, "status samples successes distinct_paths verified_failures unverified "
                                  "infra_failures cleanup_verified")
        summary["groups"] = {
            group_id: {name: fields(row, "terminal_reason tools reference task_reward infra_status verifier")
                       for name, row in group["branches"].items()}
            for group_id, group in capture["groups"].items()
        }
        print(json.dumps(summary, indent=2, allow_nan=False))
        return
    if not args.output:
        parser.error("--matrix and --incomplete require --output")
    data = incomplete_report(args.capture) if args.incomplete else report(args.capture, args.matrix)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
