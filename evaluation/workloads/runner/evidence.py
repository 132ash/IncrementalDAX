"""Check VM lineage, physical operations and cleanup from the original receipts."""
from collections import Counter, defaultdict
from hashlib import sha256
import json

from evaluation.workloads.common.sampling import flash
from evaluation.workloads.tasks.xarray import legacy as xarray
from evaluation.workloads.runner import metrics
from evaluation.workloads.runner.engine import observable, rollout_shell
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.vm import dax_evidence, ram

BUILDS = {"A": "002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b",
          "C": "83b89b9a993dbbed6d71ffa387da8b0dfbfc765fa345efb36486eabffc2c8c33"}


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream]


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def clean(record):
    check(record["credentials_removed"] and not any(record[k] for k in
          ("forced_stop", "processes", "errors", "mounts", "ublk")), "service not clean")


def paths(folder, graph, r):
    """Match concurrent work by path, then partition barrier events by time."""
    events = r["events"]
    metrics.verify_events(graph, r)
    vms = {v["sandbox_id"]: v for v in r["evidence"]["vms"]}
    ram.audit_ram(events, vms, waves=True)
    dax_evidence.validate_dax(events, r["backend"], fair=True)
    if graph["task"] == "xarray" and graph.get("origin") not in ("epcc-tools", "codex-cli", "epcc-flash"):
        xarray.audit(graph)
        graph = xarray.expand(graph)
    raw = rows(folder / "feedback.jsonl")
    feedback = {v["event"]: v for v in raw}
    check(len(raw) == len(feedback), "duplicate feedback")
    source = graph.get("source", graph)
    runtime_reader = None
    if (source.get("schedule") == flash.MAVEN_SCHEDULE and graph.get("digests_only")
            and folder.parent.parent.name == "replay"):
        from evaluation.workloads.tasks.maven.jvm import load
        runtime_reader = load(folder.parents[3], source)
    if source.get("protocol"):
        check(all(e.get("resolver_options") == "attempts:0" for e in events if e["kind"] == "START"),
              "different shell resolver")
    if flash.maven_graph(source):
        check(all(e.get("shell_limit") == source["limits"]["process_limit"]
                  and e.get("shell_env_id") == identity(source["limits"]["shell_env"])
                  for e in events if e["kind"] == "START"), "different Maven process defaults")
    if (source.get("scope") == "maven-fork" or source.get("protocol")) and not graph.get("digests_only"):
        dispatched = rows(folder / "dispatch.jsonl")
        expected = [dict(event=e["event_id"], branch=e["branch_id"], kind=e["kind"],
                         command=feedback[e["event_id"]]["command"], stdin="", timeout=900)
                    for e in events if e["kind"] in ("TOOL", "SCORE", "ARTIFACT", "VERIFY")]
        check(dispatched == expected, "unpaired fork dispatch")
    by_path = defaultdict(list)
    for e in events:
        check(0 <= e["start_ns"] <= e["end_ns"] <= r["elapsed_ns"], "invalid event range")
        if e["kind"] not in ("RETAIN", "RELEASE"):
            by_path[e["branch_id"]].append(e)
    wave_paths = [[p["id"] for p in w["paths"]] for w in graph["waves"]]
    bounds = [min(by_path[b][0]["start_ns"] for b in names) for names in wave_paths] + [r["elapsed_ns"]]
    check(len(vms) == len(by_path) == len(r["evidence"]["vms"])
          and len({e["event_id"] for seq in by_path.values() for e in seq}) == sum(map(len, by_path.values()))
          and {seq[0]["sandbox_id"] for seq in by_path.values()} == set(vms), "VM coverage")
    held, saved, retired, observations = {}, {}, {}, {}
    waves, peak, barriers = [], 0, 0
    for n, (wave, begin, end) in enumerate(zip(graph["waves"], bounds, bounds[1:]), 1):
        live = set(held)
        entries, saves, exits = [], [], []
        for p in wave["paths"]:
            branch, parent = p["id"], p["parent"]
            seq = by_path.pop(branch)
            first, last = seq[0], seq[-1]
            entries.append(first)
            exits.append(last)
            expected = ["FORK" if parent else "START", *(op["kind"] for op in p["ops"])]
            if p["save"]:
                expected.append("SNAPSHOT")
            check([e["kind"] for e in seq] == expected + ["RETIRE"], "unexpected path " + branch)
            sid = first["sandbox_id"]
            cursor = begin
            for event in seq:
                check(cursor <= event["start_ns"] and event["end_ns"] <= end
                      and event["end_ns"] - event["start_ns"] == event["elapsed_ns"]
                      and event["sandbox_id"] == sid, "path timing or identity")
                cursor = event["end_ns"]
            if parent:
                check(parent in live and retired[parent] <= first["start_ns"]
                      and first["parent_branch_id"] == first["checkpoint_id"] == parent
                      and first["snapshot_id"] == held[parent], "wrong or live parent")
            retired[branch] = last["end_ns"]
            if p["save"]:
                save = seq[-2]
                check(save["checkpoint_id"] == branch and save["snapshot_id"] not in saved.values()
                      and last["end_ns"] <= save["post_exit_at_ns"] <= end, "save identity or barrier")
                held[branch] = saved[branch] = save["snapshot_id"]
                saves.append(save)
            need_first = bool(parent)
            for index, (op, e) in enumerate(zip(p["ops"], seq[1:])):
                check(index == e["index"], "action index")
                if op["kind"] == "WAIT":
                    continue
                f = feedback.pop(e["event_id"], None)
                check(f is not None, f"missing VM feedback for {branch} at operation {index}")
                observed = observable(f["actual"], command=op["command"], verbatim=rollout_shell(graph))
                if source.get("protocol") and graph.get("digests_only"):
                    from evaluation.workloads.common.replay.replay import (
                        GUEST_RULE,
                        MAVEN_UNITS,
                        compare_operation,
                        guest_evidence,
                    )
                    check(e.get("reader") == (MAVEN_UNITS if flash.maven_graph(source) else None),
                          "inconsistent runtime reader")
                    guest = guest_evidence(r, e) if op.get("replay_rules") == [GUEST_RULE] else None
                    if op["expected"] in (runtime_reader or {}).get("available", {}):
                        guest = f["actual"].get("root_available_kib")
                    check(e.get("reader_digest") == (runtime_reader or {}).get("digest"), "mixed JVM reader")
                    raw_id, compared, reason = compare_operation(graph, op, observed, guest=guest,
                                                                  reader=e.get("reader"), runtime=runtime_reader)
                    check(not reason and raw_id == e["raw_feedback_id"], "replay evidence mismatch")
                else:
                    if "replay_expected" in op and graph["strategy"].startswith("rollout-"):
                        from evaluation.workloads.common.replay.replay import compare_feedback
                        observed = compare_feedback(graph, observed)
                    compared = identity(observed)
                check(f["command"] == op["command"] and f["branch"] == branch
                      and not f["actual"].get("timed_out") and f["actual"]["exit_code"] == e["exit_code"]
                      and compared == e["feedback_id"],
                      "feedback identity")
                check(e["before"]["diskseq"] == e["after"]["diskseq"] == vms[sid]["diskseq"]
                      and min(metrics.blocks(e, k) for k in ("read", "write")) >= 0, "root I/O identity")
                if need_first and e["kind"] == "TOOL":
                    check(e["start_ns"] <= first["start_ns"] + e["restore_to_first_ns"] <= e["end_ns"],
                          "incorrect first tool boundary")
                    need_first = False
                else:
                    check("restore_to_first_ns" not in e, "extra first tool")
                if e["kind"] in ("SCORE", "VERIFY"):
                    passed = e["exit_code"] == 0
                    if rollout_shell(graph):
                        from evaluation.workloads.common.sampling.rollout import verdict
                        passed = verdict(f["actual"])["passed"]
                    check(e["passed"] == int(passed), "pass count")
                observations[n, branch, index] = (e, op.get("action"))
        start_exit = min(e["start_ns"] for e in exits)
        stop_exit = max(e["end_ns"] for e in exits)
        start_save = min((e["start_ns"] for e in saves), default=start_exit)
        check(begin <= start_save <= start_exit <= stop_exit <= end
              and all(e["end_ns"] <= start_exit for e in saves), "wave boundaries")
        peak = max(peak, len(held))
        tail = [e for e in events if e["kind"] in ("RETAIN", "RELEASE") and begin <= e["start_ns"] < end]
        barriers += len(tail)
        releases = [e for e in tail if e["kind"] == "RELEASE"]
        check(all(stop_exit <= e["start_ns"] <= e["end_ns"] <= end for e in tail)
              and [e["branch_id"] for e in releases] == wave["release"]
              and Counter(e["branch_id"] for e in tail if e["kind"] == "RETAIN")
              == Counter(live.difference(wave["release"])), "release wave")
        for e in releases:
            check(held.pop(e["branch_id"]) == e["snapshot_id"], "wrong snapshot released")
        waves.append(dict(wave=n, begin=begin, end=end, task_ns=start_save-begin,
                          save_ns=start_exit-start_save, exit_ns=stop_exit-start_exit, tail_ns=end-stop_exit,
                          held=len(held), releases=len(releases), entries=entries, saves=saves, exits=exits))
    check(not held and not by_path and not feedback and peak == r["peak_snapshots"]
          and barriers == sum(e["kind"] in ("RETAIN", "RELEASE") for e in events), "incomplete graph")
    check(bounds[0] + sum(w[k] for w in waves for k in ("task_ns", "save_ns", "exit_ns", "tail_ns"))
          == r["elapsed_ns"], "wave accounting")
    return waves, observations
