"""Recheck two independent S replays of a registered engineering fork."""
import argparse
from collections import Counter
import json
from pathlib import Path

from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, PROTOCOL, verdict
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.runner.backends import CLEAR_BUILD
from evaluation.workloads.runner.engine import observable
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.main_report import _guest_size, measure
from evaluation.workloads.runner.run import approved_rollout, read_graph
from evaluation.workloads.common.replay import replay
from evaluation.workloads.common.sampling.provenance import rollout
from evaluation.setup.experiment.readiness import backing


class Divergence(ValueError):
    """Only publish coordinates from an approved graph, never the command or output."""
    def __init__(self, number, key, reason):
        super().__init__(reason)
        self.location = dict(replay=number, branch=key[0], operation=key[1] + 1, reason=reason)


def feedback(graph, ops, folder, result, number):
    # Feedback is appended on completion. When siblings are in flight a
    # cancelled dispatch can precede the actual first mismatch in event order.
    modern = graph.get("protocol") == PROTOCOL
    events = result.get("events")
    if events is None:
        events = rollout.read(folder / "failed-events.json")
        # Interrupted runs may have no final guest capability table. Recover
        # the recorded stop from the failed event and its pinned graph entry.
        stop_path = folder / "first-divergence.json"
        if modern and stop_path.is_file():
            stop = rollout.read(stop_path)
            event, = (e for e in events if e.get("event_id") == stop["event"])
            key = event["branch_id"], event["index"]
            op = ops[key]
            check(stop["graph"] == graph["digest"] and stop["branch"] == key[0]
                  and stop["operation"] == key[1] + 1 and stop["kind"] == op["kind"] == event["kind"]
                  and stop["raw_expected"] == op["expected"] and stop["raw_actual"] == event["raw_feedback_id"]
                  and stop["actual"] == event["feedback_id"]
                  and stop["expected"] == op.get("replay_expected", op["expected"])
                  and stop["reason"] in ("status", "script_state", "capture", "rules", "feedback",
                                          "guest_evidence", "guest_inventory", "diagnostic"),
                  "unverified first difference")
            raise Divergence(number, key, stop["reason"])
    # RELEASE has no tool RPC and does not carry an event_id.
    replies = [e for e in events if e["kind"] in ("TOOL", "SCORE", "ARTIFACT", "VERIFY")]
    events = {e["event_id"]: e for e in replies}
    check(len(events) == len(replies), "duplicate event id")
    observed, checks = {}, {}
    changed, truncated, rules = [], [], Counter()
    for row in rollout.rows(folder / "feedback.jsonl"):
        event = events[row["event"]]
        key = event["branch_id"], event["index"]
        op = ops[key]
        actual = row["actual"]
        check(key not in observed, "duplicate reply")
        if event["kind"] != op["kind"] or row["branch"] != key[0] or row["command"] != op["command"]:
            raise Divergence(number, key, "command")
        view = observable(actual, verbatim=True)
        if modern:
            guest = replay.guest_evidence(result, event) if op.get("replay_rules") == [replay.GUEST_RULE] else None
            observed[key], _, reason = replay.compare_operation(graph, op, view, guest=guest)
            if reason:
                raise Divergence(number, key, reason)
        else:
            if actual.get("timed_out") or actual["exit_code"] != op["status"]:
                raise Divergence(number, key, "status")
            observed[key] = identity(view)
            compared = identity(replay.compare_feedback(graph, view)) if "replay_expected" in op else observed[key]
            if compared != op.get("replay_expected", op["expected"]):
                raise Divergence(number, key, "feedback")
        if view["stdout_truncated"] or view["stderr_truncated"]:
            truncated.append([key[0], key[1] + 1])
        if observed[key] != op["expected"]:
            changed.append([key[0], key[1] + 1])
            rules.update(op.get("replay_rules", ()))
        if op["kind"] == "VERIFY":
            score = verdict(actual)
            if score != graph["scores"][key[0]]:
                raise Divergence(number, key, "verdict")
            checks[key[0]] = score["checks"]
    check(observed.keys() == ops.keys(), "missing or extra reply")
    report = dict(feedback=len(observed), different_from_sample=len(changed), changed_operations=sorted(changed),
                  terminals_passed=sum(all(v.values()) for v in checks.values()), checks=checks)
    if modern:
        report.update(exact=len(observed) - len(changed), matched_by_rules=len(changed),
                      changed_by_rule=dict(rules), truncated_operations=sorted(truncated),
                      first_raw_difference=next(iter(changed), None), first_divergence=None)
    return observed, report


def verify(base, batches=()):
    source, = approved(base)
    graph = read_graph(source)
    modern = graph.get("protocol") == PROTOCOL
    check(graph.get("scope") in FORK_SCOPES and (modern or graph["task"] == "maven")
          and approved_rollout(source, graph, engineering=True) == [source], "expected one approved engineering fork")
    paths = [p for wave in graph["waves"] for p in wave["paths"]]
    ops = {(p["id"], i): op for p in paths for i, op in enumerate(p["ops"])}
    kinds = Counter(op["kind"] for op in ops.values())
    check(set(kinds) == {"TOOL", "ARTIFACT", "VERIFY"} and kinds["ARTIFACT"] == kinds["VERIFY"] == 2,
          "unexpected inference wait or incomplete terminal checks")
    tools = {p["id"]: [o["command"] for o in p["ops"] if o["kind"] == "TOOL"] for p in paths}
    branches = [p["id"] for p in graph["waves"][1]["paths"]]
    batches = batches or ("check1", "check2")
    check(len(batches) == 2, "supply two replay directories")
    runs, builds, reports, sizes = set(), set(), [], set()
    seed = first = None
    for number, batch in enumerate(batches, 1):
        directory = (base / batch).resolve(strict=True)
        folder = directory / "replay" / source.stem / "S"
        target = rollout.read(directory / "target.json")
        check(target["optimization_build"] == CLEAR_BUILD and not (directory / "costs").exists()
              and not (directory / "sample").exists(), "expected a replay-only directory")
        if not (folder / "result.json").exists() and (folder / "failed-events.json").exists():
            feedback(graph, ops, folder, {}, number)
            raise ValueError("incomplete run")
        raw = (folder / "result.json").read_bytes()
        result = json.loads(raw)
        observed, report = feedback(graph, ops, folder, result, number)
        root, = [e for e in result["events"] if e["kind"] == "START"]
        check(root.get("resolver_options") == "attempts:0", "missing offline guest resolver policy")
        check(root.get("shell_limit") == graph.get("shell_limit"), "different guest process limits")
        check(result["input_digest"] == graph["input"]["input_digest"], "different sampled input")
        # measure verifies cold backing, FLUSH, guest size, private writes and cleanup.
        # paths rechecks parent exit, private uppers, releases and each VM reply.
        row, _ = measure(folder, graph, target, raw)
        sizes.add(_guest_size(graph, target))
        check(len(sizes) == 1, "different replay guest sizes")
        rollout.paths(folder, graph, result)
        check(not any(row[k] for k in ("cap_hits", "oom", "oom_kill")), "memory limit exceeded")
        events = Counter(e["kind"] for e in result["events"])
        check((events["START"], events["SNAPSHOT"], events["FORK"], events["RETIRE"],
               events["RELEASE"], events["WAIT"]) == (1, 1, 2, 3, 1, 0), "wrong physical fork")
        current = backing(folder)
        check(seed is None or seed == current, "different image backing")
        seed = current
        runs.add(result["run_id"])
        builds.add(row["build"])
        if first is None:
            first = observed
        reports.append(dict(report, result_sha256=row["result_sha256"], events=dict(events)))
    check(len(runs) == len({r["result_sha256"] for r in reports}) == 2 and len(builds) == 1,
          "reused replay or different build")
    report = dict(graph_sha256=graph["digest"], sample_sha256=graph["sample_digest"], build_id=builds.pop(),
                  resolver_options="attempts:0", operations=dict(kinds),
                  normalized=sum(o.get("replay_expected", o["expected"]) != o["expected"] for o in ops.values()),
                  tools_by_path={b: len(steps) for b, steps in tools.items()},
                  common_suffix_commands=len(set(tools[branches[0]]) & set(tools[branches[1]])),
                  nonzero_tools=sum(o["status"] != 0 for o in ops.values() if o["kind"] == "TOOL"),
                  distinct_suffixes=tools[branches[0]] != tools[branches[1]],
                  raw_reply_differences_between_replays=sum(first[k] != observed[k] for k in first),
                  replays=reports, verified=True)
    if modern:
        cpu, mib = sizes.pop()
        report.update(protocol=graph["protocol"], task=graph["task"], input_digest=graph["input"]["input_digest"],
                      distinct_artifacts=len({o["expected"] for o in ops.values() if o["kind"] == "ARTIFACT"}),
                      vcpu=cpu, memory_mib=mib, comparison_rules=dict(Counter(
                          r for o in ops.values() for r in o.get("replay_rules", ()))))
        if graph.get("guest_profile"):
            report.update(guest_profile=graph["guest_profile"], base_graph_sha256=graph["base_digest"])
        if "shell_limit" in graph:
            report["shell_limit"] = graph["shell_limit"]
        if graph["task"] == "c4":
            masks = {p["id"]: next(o["c4_scripts"] for o in reversed(p["ops"]) if o["kind"] == "TOOL")
                     for p in paths}
            check(masks[paths[0]["id"]], "missing parent work")
            report["scripts_after_last_tool"] = {b: dict(compress=bool(m & 1), decompress=bool(m & 2))
                                                  for b, m in masks.items()}
    else:
        report.update(base_graph_sha256=graph.get("base_digest"), clock_profile=graph.get("clock_profile"))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("batches", nargs="*", type=Path, help="two directories relative to base or absolute")
    args = parser.parse_args()
    try:
        report = verify(args.base.resolve(strict=True), args.batches)
    except Divergence as exc:
        report = dict(verified=False, first_divergence=exc.location)
    except (OSError, ValueError, KeyError, IndexError, TypeError, StopIteration):
        report = dict(verified=False, error="invalid_or_incomplete_receipt")
    print(json.dumps(report, indent=2, sort_keys=True))
    raise SystemExit(0 if report["verified"] else 1)
