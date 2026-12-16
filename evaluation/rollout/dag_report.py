"""Audit the nine four-path DAG replay matrices without starting guests or models."""
import argparse
from collections import Counter
import csv
import json
from math import isfinite
from pathlib import Path
from statistics import fmean

from .backends import A_DEFAULTS, MAIN_BACKENDS
from .capture_report import compare_event, concurrency, fields, key, report as capture_report
from .comparison import paired_rows
from .events import check, identity, load_campaign
from .matrix import validate_receipt
from .replay import physical_events, timing_plan
from .replay.parent import audit_replacements

A, C = MAIN_BACKENDS
TASKS = {"xarray": "pydata__xarray-6992", "hf": "hf-model-inference", "c4": "reshard-c4-data"}
STRATEGIES = {"grpo": "cold-grpo", "bpo": "bpo", "tvcache": "oracle-tvcache"}
PATHS = 4
CHECKPOINT_PAUSE_NS = 100_000_000
SINGLE = "single_pair_not_counterbalanced"
BALANCED = "two_counterbalanced_pairs"


def audit_tree(prefix, events):
    """Check every physical checkpoint and restore against the prefix partition."""
    roots, splits = prefix["roots"], prefix["splits"]

    def names(kind):
        return sorted(e["branch_id"] for e in events if e["kind"] == kind)

    check(all(roots) and sorted(g[0] for g in roots) == names("START")
          and sorted(b for g in roots for b in g) == names("VERIFY"), "different TVCache roots")
    groups = {g[0]: (0, g) for g in roots}
    restores = []
    for split in splits:
        owner, turn, children = split["owner"], split["turn"], split["groups"]
        parent_turn, members = groups.pop(owner, (0, []))
        check(turn > parent_turn and len(children) > 1 and all(children) and children[0][0] == owner
              and sorted(b for g in children for b in g) == sorted(members), "invalid TVCache split")
        groups.update({g[0]: (turn, g) for g in children})
        restores.extend(g[0] for g in children[1:])
    check(sorted(restores) == names("FORK") and len(groups) == PATHS
          and sorted((s["owner"], s["turn"]) for s in splits)
          == sorted((e["branch_id"], e["turn_id"]) for e in events if e["kind"] == "SNAPSHOT"),
          "different TVCache checkpoint or fork")


def coverage(row, meta):
    """Use completed operations, not the configured fanout or VM limit."""
    events = row["events"]
    check(len({e["event_id"] for e in events}) == len(events) == meta["event_count"]
          and all(e["run_id"] == row["run_id"] for e in events), "missing or duplicate replay events")
    kinds = Counter(e["kind"] for e in events)
    ops = Counter(item["operation"] for item in row["lifecycle"])
    audit_replacements(row, meta["strategy"])
    starts, restores, checkpoints = (ops[k] for k in ("start", "fork", "snapshot"))
    forks = kinds["FORK"]
    replacements = checkpoints if row.get("parent_policy") == "restore" else 0
    check((starts, restores, checkpoints) == (kinds["START"], forks + replacements, kinds["SNAPSHOT"])
          and restores == row.get("physical_restores", restores)
          and starts + restores == len(row["vm_lifetimes"])
          and starts + forks == kinds["RETIRE"] == PATHS
          and checkpoints == len(row["snapshot_lifetimes"]) == kinds["RELEASE"], "incomplete VM lifecycle")
    if "hf_input" in meta:
        check(row["physical_restores"] == restores, "missing restore count")
        launches = {e["sandbox_id"]: e for e in physical_events(events) if e["kind"] == "FORK"}
        lifecycle = {op["sandbox_id"]: op for op in row["lifecycle"] if op["operation"] == "fork"}
        check(launches.keys() == lifecycle.keys() and len(launches) == restores and all(
            op["snapshot_id"] == launches[vm]["snapshot_id"] and
            0 < op["executable_ready_ns"] <= launches[vm]["elapsed_ns"] - launches[vm]["vm_queue_ns"]
            for vm, op in lifecycle.items()), "wrong restore lifecycle identity or timing")
    check(kinds["TOOL"] == row["planned_tools"] == row["returned_tools"] > 0
          and all(e.get("execution_match") is True for e in events if e["kind"] == "TOOL"),
          "incomplete tool execution")
    verified = [e for e in events if e["kind"] == "VERIFY"]
    check(kinds["TERMINAL"] == len(verified) == len(row["terminal"]) == PATHS
          and all(t["sample"] and t["terminal_reason"] == "stop" for t in row["terminal"]),
          "requires four naturally finished and verified paths")
    check(all(not e["verifier"]["timed_out"] and (e["verifier"]["exit_code"] == 0) == e["task_reward"]
              for e in verified), "verifier outcome differs from reward")
    verifiers = {e["branch_id"]: fields(e["verifier"], "exit_code pytest") for e in verified}
    check(len(verifiers) == PATHS and len({e["group_id"] for e in events}) == 1, "expected one group")
    if meta["task_id"] == TASKS["xarray"]:
        check(all(v["exit_code"] != 0 or (v["pytest"] or {}).get("passed") == 12
                  for v in verifiers.values()), "Xarray success requires 12 passing tests")
    waits = sorted((*key(e), e["turn_id"], e["requested_ns"]) for e in events if e["kind"] == "MODEL_WAIT")
    recorded = row["think_time"] == "recorded"
    if not recorded:
        check(row["timing"]["wait_requested_ns"] == row["timing"].get("wait_actual_ns") == 0
              and all(e["requested_ns"] == e.get("actual_ns") == 0 for e in events if e["kind"] == "MODEL_WAIT"),
              "nonzero model wait in zero-wait replay")
    pause = row.get("checkpoint_pause_ns", 0)
    snaps = [e for e in events if e["kind"] == "SNAPSHOT"]
    check(all(e.get("checkpoint_pause_requested_ns", 0) == pause
              and pause <= e.get("checkpoint_pause_ns", 0) <= e["end_ns"] - e["start_ns"] for e in snaps)
          and sum(e.get("checkpoint_pause_ns", 0) for e in snaps) == row["timing"].get("checkpoint_pause_ns", 0),
          "inconsistent checkpoint pause")
    rewards = sorted((*key(t), t["task_reward"]) for t in row["terminal"])
    check({w[:2] for w in waits} == {r[:2] for r in rewards}, "missing path waits")
    strategy = meta["strategy"]
    shared = 0
    if strategy == "cold-grpo":
        check(starts == PATHS and checkpoints == 0, "expected four independent starts")
    elif strategy == "bpo":
        turns = [e["turn_id"] for e in events if e["kind"] == "SNAPSHOT"]
        check(starts == 1 and forks == 3 and turns == [meta["branch_turn"]] == [2],
              "expected a turn-two BPO checkpoint and three restores")
    else:
        prefix = meta["offline_prefix"]
        shared = prefix["shared_tools"]
        no_match = prefix.get("allowlist_source") == "history" and shared == forks == checkpoints == 0
        check(forks == prefix["forks"] and checkpoints == prefix["snapshots"]
              and prefix["executed_tools"] == kinds["TOOL"] == prefix["original_tools"] - shared
              and (no_match or min(shared, forks, checkpoints) > 0),
              "missing or inconsistent TVCache prefix reuse")
        if "splits" in prefix or prefix.get("allowlist_source") == "history":
            audit_tree(prefix, events)
    cuts = sorted({e["turn_id"] for e in events if e["kind"] == "SNAPSHOT"})
    requested = row["timing"]["wait_requested_ns"] / 1e9
    return dict(starts=starts, forks=forks, physical_restores=restores, checkpoints=checkpoints,
                tools=kinds["TOOL"], shared_tools=shared,
                matched=len(verified), successful=row["successful_rollouts"], model_waits=len(waits),
                requested_wait_sum_s=requested, recorded_wait_sum_s=requested if recorded else None,
                recorded_wait_schedule_id=identity(waits) if recorded else None,
                wait_schedule_id=identity(waits), rewards=rewards, verifiers=verifiers, checkpoint_turns=cuts)


def wait_wall(row):
    """Wall time with one or more MODEL_WAIT events in progress, including overlap with tools."""
    spans = [(e["start_ns"], e["end_ns"]) for e in row["events"]
             if e["kind"] == "MODEL_WAIT" and e.get("actual_ns", e["requested_ns"])]
    changes = concurrency(spans, row["elapsed_ns"])["changes_ns"]
    return sum(end - start for (start, n), (end, _) in zip(changes, changes[1:]) if n) / 1e9


OPS = ("START", "SNAPSHOT", "FORK", "TOOL", "VERIFY", "RETIRE", "RELEASE")


def operation_seconds(result, kind):
    return sum(e["end_ns"] - e["start_ns"] - e.get("checkpoint_pause_ns", 0)
               - e.get("parent_retire", {}).get("elapsed_ns", 0)
               for e in physical_events(result["events"]) if e["kind"] == kind) / 1e9


def summarize(state, task, strategy, wait="recorded"):
    meta = state["context"]["campaign"]
    cases, attempts = state["cases"], state["attempts"]
    check(state["status"] == "PASS" and len(cases) in (2, 4) and [a["case"] for a in attempts] == cases,
          "incomplete matrix or extra attempts")
    check(meta["source"] == "live_llm" and meta["task_id"] == TASKS[task]
          and meta["strategy"] == STRATEGIES[strategy], "unexpected campaign")
    order = [c["backend"] for c in cases]
    check(order[:2] in ([A, C], [C, A]) and (len(cases) == 2 or order[2:] == order[:2][::-1]),
          "expected one A/C pair or two opposite-order pairs")
    records = []
    pause = CHECKPOINT_PAUSE_NS if wait == "zero" else 0
    for i, attempt in enumerate(attempts):
        case, result = attempt["case"], attempt["result"]
        check(case["case_id"] == identity({k: v for k, v in case.items() if k != "case_id"})[:20]
              and case["campaign_identity"] == identity(meta) and case["round"] == 1 + i // 2
              and all(case[k] == meta[k] for k in ("source", "campaign_id", "events_sha256"))
              and case["workload"] == result["workload"] == meta["task_id"]
              and case["rollout"] == result["mode"] == meta["strategy"], "different case or campaign")
        check(attempt["status"] == result["status"] == "PASS" and case["expected_rollouts"] == PATHS
              and case["resources"] == meta["resources"] and all(case[k] is v for k, v in A_DEFAULTS.items())
              and case["require_prepared"] and not case["cold"] and not case["cache"] and case["verify"]
              and case["monitor_profile"] == result["monitor_profile"] == "light",
              "requires verified prepared-image runs with natural cache and light monitoring")
        check(case["think_time"] == result.get("think_time", wait) == wait
              and case.get("checkpoint_pause_ns", 0) == result.get("checkpoint_pause_ns", 0) == pause,
              "different wait mode or checkpoint pause")
        validate_receipt(case, result)
        records.append(dict(case | result, source_split=case["source"], cache_enabled=case["cache"]))
    check(len({r["run_id"] for r in records}) == len(records) and len({r["host_id"] for r in records}) == 1
          and all(len({(r["build_id"], r["config_id"]) for r in records if r["backend"] == b}) == 1
                  for b in MAIN_BACKENDS), "duplicate run or changed host/build")
    pairs = paired_rows(records)
    for pair in pairs:
        check(pair["status"] == "PAIRED", pair.get("reason", "unpaired results"))
    rounds = len(records) // 2
    metrics = {}
    for metric, name, scale in (("elapsed_ns", "elapsed_s", 1e9), ("memory_peak_bytes", "peak_gib", 2**30),
                                ("memory_gib_seconds", "memory_gib_seconds", 1)):
        rows = [p for p in pairs if p["metric"] == metric]
        check(len(rows) == rounds and all(isfinite(p[k]) and p[k] > 0 for p in rows for k in ("before", "after")),
              "missing or invalid paired " + metric)
        metrics[name] = {b: fmean(p[k] for p in rows) / scale for b, k in ((A, "before"), (C, "after"))}
    metrics["rollouts_per_hour"] = {b: PATHS * 3600 / metrics["elapsed_s"][b] for b in MAIN_BACKENDS}
    metrics["model_wait_wall_s"] = {b: fmean(wait_wall(r) for r in records if r["backend"] == b)
                                    for b in MAIN_BACKENDS}
    metrics["outside_model_wait_s"] = {b: metrics["elapsed_s"][b] - metrics["model_wait_wall_s"][b]
                                       for b in MAIN_BACKENDS}
    metrics["checkpoint_pause_sum_s"] = {
        b: fmean(r["timing"].get("checkpoint_pause_ns", 0) for r in records if r["backend"] == b) / 1e9
        for b in MAIN_BACKENDS
    }
    for kind in OPS:
        # Cumulative work, including parallel requests. Not additive with wall time.
        metrics[kind.lower() + "_sum_s"] = {
            b: fmean(operation_seconds(r, kind) for r in records if r["backend"] == b) for b in MAIN_BACKENDS
        }
    for values in metrics.values():
        values["change_percent"] = (values[C] / values[A] - 1) * 100 if values[A] else None
    counts = coverage(records[0], meta)
    check(all(coverage(r, meta) == counts for r in records[1:]), "different coverage, waits or rewards")
    feedback_changes = [sum(e.get("strict_match") is False for e in r["events"] if e["kind"] == "TOOL")
                        for r in records]
    return dict(task_id=meta["task_id"], strategy=meta["strategy"], campaign_id=meta["campaign_id"],
                wait=wait, checkpoint_pause_ns=pause,
                campaign_identity=identity(meta), host_id=records[0]["host_id"],
                events_sha256=meta["events_sha256"], order=order, run_ids=[r["run_id"] for r in records],
                feedback_changes=feedback_changes, image_digest=meta["image"]["digest"], resources=meta["resources"],
                config_ids={r["backend"]: r["config_id"] for r in records},
                rounds=rounds, design=SINGLE if rounds == 1 else BALANCED, coverage=counts, metrics=metrics)


def audit_frozen(state, case, directory, *, oracle):
    """Verify both runs against the on-disk trace, including dependencies and per-path waits."""
    meta, events = load_campaign(directory / "campaign.json")
    check(meta == state["context"]["campaign"], "matrix differs from frozen campaign")
    if not oracle:
        source = capture_report(directory.parent, [])
        c = source["capture"]
        check(c["status"] == "PASS" and c["cleanup_verified"] and c["samples"] == PATHS
              and c["successes"] == case["coverage"]["successful"] and c["infra_failures"] == c["unverified"] == 0,
              "incomplete or inconsistent capture")
        branches = next(iter(c["groups"].values()))["branches"]
        paths = {b: fields(r, "terminal_reason tools observed_wait_ns parent_branch_id reference") for b, r in branches.items()}
        case["capture"] = dict(fields(c, "samples successes distinct_paths infra_failures unverified cleanup_verified"),
                               paths=paths, provider=source["provider"], elapsed_s=c["timing"]["elapsed_ns"] / 1e9,
                               **fields(c["model"], "requests retries reported_tokens finish_reasons "
                                                    "unknown_usage_attempts request_status"))
    if meta["strategy"] != "bpo":
        arrivals = [e for e in events if e["kind"] == "ARRIVE"]
        check(len(arrivals) == PATHS and all(not e["after"] and not e["payload"]["arrival_ns"] for e in arrivals),
              "sampling queue leaked into replay arrivals")
    wait = case["wait"]
    recorded = sorted((*key(e), e["turn_id"], e["payload"]["observed_wait_ns"])
                      for e in events if e["kind"] == "MODEL_WAIT")
    case["coverage"].update(recorded_wait_sum_s=sum(w[-1] for w in recorded) / 1e9,
                            recorded_wait_schedule_id=identity(recorded))
    peaks = []
    for attempt in state["attempts"]:
        result = attempt["result"]
        rows = {e["event_id"]: e for e in result["events"]}
        terminals = {key(t): t for t in result["terminal"]}
        for e in events:
            row = rows[e["event_id"]]
            check(key(e) == key(row) and row["kind"] == e["kind"] and row["turn_id"] == e["turn_id"]
                  and 0 <= row["start_ns"] <= row["end_ns"] <= result["elapsed_ns"]
                  and all(rows[p]["end_ns"] <= row["start_ns"] for p in e["after"]),
                  "different event or broken dependency: " + e["event_id"])
            diff = compare_event(e, row, terminals[key(e)], wait, tool_check="execution")
            check(diff["status"] == "PASS" and (not e["payload"].get("oracle_shared") or diff["strict_match"]),
                  "different frozen result: " + e["event_id"])
            if e["kind"] == "VERIFY":
                expected = e["payload"]["verifier"]
                check(fields(row["verifier"], "exit_code pytest") == fields(expected, "exit_code pytest"),
                      "different frozen verifier")
        peaks.append(result["peak_live"])
    critical = timing_plan(events)["critical_path_ns"] / 1e9
    case.update(peak_live_vms=peaks, recorded_wait_critical_path_s=critical,
                wait_critical_path_s=critical if wait == "recorded" else 0)


def run_rows(name, state, case):
    """Export only identifiers and measurements from the audited receipts."""
    counts = case["coverage"]
    for index, attempt in enumerate(state["attempts"]):
        r = attempt["result"]
        elapsed = r["elapsed_ns"] / 1e9
        cpu = r.get("host_total_cpu", {}).get("usage_usec")
        io = r.get("io_delta", {})
        yield dict(
            scenario=name, sequence=index + 1, pair=attempt["case"]["round"], backend=r["backend"],
            campaign=case["campaign_id"], events_sha256=case["events_sha256"], run_id=r["run_id"],
            elapsed_s=elapsed, paths_per_h=round(PATHS * 3600 / elapsed, 4),
            peak_gib=round(r["memory_peak_bytes"] / 2**30, 6), gib_s=round(r["memory_gib_seconds"], 6),
            anon_peak_gib=round(r["anon_peak_bytes"] / 2**30, 6) if "anon_peak_bytes" in r else None,
            cpu_s=cpu / 1e6 if cpu is not None else None, read_bytes=io.get("rbytes"), write_bytes=io.get("wbytes"),
            live_peak=r.get("peak_live"), starts=counts["starts"], snapshots=counts["checkpoints"], forks=counts["forks"],
            tools=r["returned_tools"], saved_tools_vs_grpo=None if case["strategy"] == "bpo" else counts["shared_tools"],
            verified=r["verified_rollouts"], passed=r["successful_rollouts"], feedback_diffs=case["feedback_changes"][index],
            model_wait_s=r["timing"]["wait_actual_ns"] / 1e9,
            checkpoint_pauses_s=r["timing"].get("checkpoint_pause_ns", 0) / 1e9,
            **{kind.lower() + "_sum_s": operation_seconds(r, kind) for kind in OPS})


def report(root, *, sampling_root=None, oracle_root=None, wait="recorded", csv_path=None):
    oracle_root = Path(oracle_root) if oracle_root else Path(root) / "oracle"
    cases = {}
    rows = []
    for task in TASKS:
        for strategy in STRATEGIES:
            name = task + "-" + strategy
            try:
                state = json.loads((Path(root) / name / "matrix.json").read_bytes())
                case = cases[name] = summarize(state, task, strategy, wait)
                if sampling_root is not None:
                    oracle = strategy == "tvcache"
                    directory = (oracle_root / task if oracle else
                                 Path(sampling_root) / TASKS[task] / case["campaign_id"] / "frozen")
                    audit_frozen(state, case, directory, oracle=oracle)
                check(all(case[k] == cases[task + "-grpo"][k] for k in ("image_digest", "resources", "config_ids")),
                      "different image, inputs or VM configuration within task")
                if strategy == "tvcache":
                    source = cases[task + "-grpo"]
                    prefix = state["context"]["campaign"]["offline_prefix"]
                    check(prefix["source_campaign_id"] == source["campaign_id"]
                          and prefix["source_events_sha256"] == source["events_sha256"]
                          and prefix["source_campaign_sha256"] == source["campaign_identity"]
                          and prefix["original_tools"] == source["coverage"]["tools"]
                          and all(case["coverage"][k] == source["coverage"][k]
                                  for k in ("wait_schedule_id", "recorded_wait_schedule_id", "rewards", "verifiers")),
                          "TVCache does not reproduce its GRPO source")
                    case["offline_prefix"] = prefix
                if csv_path:
                    rows.extend(run_rows(name, state, case))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ValueError(f"{name} — {exc}") from exc
    check(len({c["host_id"] for c in cases.values()}) == 1, "different hosts in one experiment")
    if csv_path:
        with Path(csv_path).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return dict(status="PASS", cases=cases, wait=wait, paths_per_case=PATHS, frozen_audited=sampling_root is not None,
                verified_per_backend=sum(c["rounds"] * PATHS for c in cases.values()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", help="default is the published four-way batch")
    parser.add_argument("--wait", choices=("recorded", "zero"))
    parser.add_argument("--sampling-root", type=Path, help="audit the original frozen traces and captures")
    parser.add_argument("--oracle-root", type=Path, help="reuse the derived graphs from another run")
    parser.add_argument("--output", type=Path, help="default ROOT/summary.json")
    parser.add_argument("--csv", type=Path, help="write one row per audited run")
    args = parser.parse_args(argv)
    try:
        if args.root is None or (args.root / "inputs.json").is_file():
            from evaluation.ablation.report import ARTIFACTS, DEFAULT_BATCH, export
            if args.wait == "recorded" or args.sampling_root or args.oracle_root:
                parser.error("the four-way batch uses locked frozen inputs and zero wait")
            root = args.root or ARTIFACTS / "ablation" / DEFAULT_BATCH
            export(root, root, csv_path=args.csv, summary_path=args.output)
            return 0
        data = report(args.root, sampling_root=args.sampling_root, oracle_root=args.oracle_root, wait=args.wait or "recorded",
                      csv_path=args.csv)
        path = args.output or args.root / "summary.json"
        path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print("A = AgentENV    C = IDAX    A/C per-run means.  * Single pair, not counterbalanced.")
    table = [["Case", "Pairs", "Start/fork/ckpt", "Tools/shared", "Match/pass", "Wall s", "Peak GiB",
              "GiB s", "Paths/h", "Frozen wait s", "Requested s", "Wait wall s"]]
    for name, case in data["cases"].items():
        c, n = case["coverage"], case["rounds"]
        pairs = [f"{d[A]:.2f}/{d[C]:.2f}" for d in (case["metrics"][k] for k in
                 ("elapsed_s", "peak_gib", "memory_gib_seconds", "rollouts_per_hour", "model_wait_wall_s"))]
        table.append([name, "1*" if n == 1 else "2", f"{c['starts']}/{c['forks']}/{c['checkpoints']}",
                      f"{c['tools']}/{c['shared_tools']}", f"{c['matched']}/{c['successful']}",
                      *pairs[:4], "n/a" if c["recorded_wait_sum_s"] is None else f"{c['recorded_wait_sum_s']:.2f}",
                      f"{c['requested_wait_sum_s']:.2f}", pairs[4]])
    widths = [max(map(len, column)) for column in zip(*table)]
    for row in table:
        print("  ".join(v.rjust(w) if i else v.ljust(w) for i, (v, w) in enumerate(zip(row, widths))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
