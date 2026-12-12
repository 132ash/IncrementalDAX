"""Compare one sealed upstream capture with offline ASB matrices. Never run a model or VM."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from .backends import A_DEFAULTS, UPSTREAM, a_options
from .comparison import policy_error
from .events import check, feedback_bytes, load_campaign, wait_components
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
    return dict(elapsed_ns=elapsed, cumulative_ns=by_kind, groups=groups,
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
    check(len(attempts) == measurement["requests"], "request count differs from capture")
    return dict(fields(measurement, "reported_tokens requests_with_usage estimated_cost_usd"),
                admission_stops=Counter(p.get("admission", {}).get("limit", p["finish_reason"])
                                        for p in waits if p.get("finish_reason") in
                                        ("budget_exhausted", "context_limit")),
                decisions=len(waits), observed_wait_ns=sum(p["observed_wait_ns"] for p in waits),
                wait_components=components, requests=len(attempts),
                retries=sum(max(0, len(p["attempts"])-1) for p in waits),
                request_status=Counter(str(a.get("status", "unknown")) for a in attempts),
                inflight=concurrency([(a["start_ns"], a["end_ns"]) for a in attempts], measurement["elapsed_ns"]))


def capture_summary(meta, events, measurement):
    for name, field in (("backend", "backend"), ("build_id", "build_id"), ("config_id", "sampling_config_id"),
                        ("workload", "task_id"), ("host_id", "host_id"), ("branch_type", "strategy")):
        check(measurement[name] == meta[field], "different capture " + name)
    if "sampling_a_settings" in meta:
        check(all(measurement.get(k) is meta["sampling_a_settings"][k] for k in A_DEFAULTS),
              "different capture A settings")
        error = policy_error(measurement)
        if error:
            raise ValueError(error)
    terminals = {(t["group"], t["branch"]): t for t in measurement["terminals"]}
    check(len(terminals) == len(measurement["terminals"]), "duplicate capture terminal")
    groups, paths = {}, defaultdict(list)
    starts, intervals, verified = {}, [], set()
    for e in events:
        g, b = key(e)
        kind, p = e["kind"], e["payload"]
        branches = groups.setdefault(g, {"branches": {}})["branches"]
        branch = branches.setdefault(b, dict(tools=0, observed_wait_ns=0, sample=False, task_reward=None))
        if kind in ("START", "FORK"):
            starts[g, b] = e["start_ns"]
            branch.update(fields(p, "parent_branch_id checkpoint_id"))
        elif kind == "RETIRE":
            intervals.append((starts[g, b], e["end_ns"]))
        elif kind == "MODEL_WAIT":
            branch["observed_wait_ns"] += p["observed_wait_ns"]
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
            verified.add((g, b))
        elif kind == "PRUNE":
            branch["pruned"] = True
    check(not terminals and sum(map(len, paths.values())) == measurement["samples"], "different capture samples")
    for g, group in groups.items():
        check(all(t["task_reward"] is None or (g, b) in verified for b, t in group["branches"].items()),
              "capture reward without verifier")
        ids = paths[g]
        group.update(samples=len(ids), distinct_paths=len(set(ids)),
                     duplicate_fraction=1-len(set(ids))/len(ids) if ids else None)
    return dict(fields(measurement, "status samples distinct_paths successes verified_failures unverified "
                                    "infra_failures zero_variance_groups setup_not_covered"),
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


def compare_event(e, row, terminal, mode, policy="strict", limit=4096):
    """Keep identifiers and differing fields only. Commands and raw failures stay private."""
    kind, p = e["kind"], e["payload"]
    out = dict(fields(e, "event_id kind turn_id"), status=row.get("status", "MISSING"))
    if "cause" in row:
        out["cause"] = row["cause"]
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
        if different and normalized(p, row, different, policy, limit):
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
    groups, snapshots, issues, corrections = {}, {}, [], []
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
        diff = compare_event(e, row, t, case["think_time"], policy, capture["max_tool_output_bytes"])
        branch["events"].append(diff)
        if "normalized_fields" in diff or diff["status"] not in ("PASS", "UNVERIFIED"):
            issue = dict(diff, group_id=g, branch_id=b)
            entry = (row.get("end_ns", float("inf")), issue)
            branch["first_strict_difference"] = branch["first_strict_difference"] or issue
            if "normalized_fields" in diff:
                corrections.append(entry)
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
    normalized_ids = [issue["event_id"] for _, issue in corrections]
    equivalent = result.get("replay_equivalent") and not issues
    strict_equivalent = equivalent and not corrections and result.get("strict_equivalent", True)
    intervals = [(v["start_ns"], v["end_ns"]) for v in result["vm_lifetimes"]] if "vm_lifetimes" in result else None
    stats = timing(rows, result.get("elapsed_ns"), intervals)
    stats.update(fields(result.get("timing", {}), "wait_requested_ns wait_actual_ns"))
    return dict(fields(case, "backend round case_id build_id config_id host_id think_time verify cache monitor_profile a_direct_io a_damon"),
                **fields(result, "run_id infra_status"), attempt=attempt["attempt"],
                feedback_policy=policy, strict_equivalent=strict_equivalent, replay_equivalent=equivalent,
                normalized_event_ids=normalized_ids,
                normalization_receipt_consistent=(result["normalized_event_ids"] == normalized_ids
                                                   if "normalized_event_ids" in result else None),
                first_strict_difference=first_strict, strict_reproduced=strict,
                strict_reproduced_fraction=strict/len(samples) if samples else None,
                status=attempt["status"], cleanup_verified=result.get("service_cleanup", {}).get("verified"),
                timing=stats, groups=groups, first_difference=first,
                samples=len(samples), reproduced=reproduced,
                reproduced_fraction=reproduced/len(samples) if samples else None,
                unverified=sum(not b["verified"] for b in samples),
                verified_successes=sum(b["verified"] and b["task_reward"] == 1 for b in samples),
                verified_failures=sum(b["verified"] and b["task_reward"] == 0 for b in samples))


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
            if c["backend"] == UPSTREAM:
                check(c["build_id"] == meta["build_id"], "upstream differs from sampling build")
                changed = ("sampling_a_settings" in meta and
                           a_options(c) != meta["sampling_a_settings"])
                check((c["config_id"] != meta["sampling_config_id"]) == changed,
                      "upstream configuration does not match recorded A switches")
        attempts, missing = [], set(cases)
        for attempt in state["attempts"]:
            cid = attempt["case"]["case_id"]
            check(cases.get(cid) == attempt["case"], "foreign matrix attempt")
            missing.discard(cid)
            attempts.append(compare_attempt(attempt, events, capture, policy))
        runs.append(dict(status=state["status"], attempts=attempts,
                         unattempted=[fields(cases[i], "case_id backend round") for i in sorted(missing)]))
    return dict(fields(meta, "source campaign_id task_id strategy events_sha256 build_id host_id sampling_config_id sampling_a_settings sampling_cold"),
                feedback_policy=policy, synthetic=meta["source"] == "fixture", capture=capture, matrices=runs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True, help="sampling/<task>/<campaign> directory")
    parser.add_argument("--matrix", type=Path, action="append", required=True, help="repeat for separate matrices")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    data = report(args.capture, args.matrix)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
