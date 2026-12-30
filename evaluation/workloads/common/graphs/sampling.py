"""Audit raw upstream VM sessions, reconcile their own ledger and reproduce the frozen graphs."""
import argparse
from collections import Counter, defaultdict
import csv
import json
from functools import partial
from io import StringIO
from pathlib import Path
import re

from evaluation.archive.workloads import codex_ledger
from evaluation.workloads.common.sampling import flash
from evaluation.workloads.inputs import ROLLOUT_GUEST, guest_size, recorded_workload, rollout_workload, workload
from evaluation.workloads.common.sampling.request_queue import HTTP_CONCURRENCY
from evaluation.workloads.common.sampling.rollout import (
    FORK_SCOPES,
    PROTOCOL,
    action_key,
    bpo_children,
    hint,
    milestone,
    observation,
    suggestions,
    terminal_failure,
    verdict,
)
from evaluation.workloads.common.graphs.rollout_inventory import (
    CODEX_REGISTRATION,
    FLASH_REGISTRATION,
    approved,
    check_binding,
    check_registration,
    expected_registration,
    register,
    registration,
)
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.common.contracts import task_spec
from evaluation.workloads.common.graphs.trie import expand
from evaluation.workloads.common.sampling.provenance import physical_paths
from evaluation.workloads.common.sampling.provenance import clean, read, rollout, sample, upstream_sample
from evaluation.workloads.common.sampling.billing import (
    flash_costs,
    flash_ledger,
    THROTTLE,
    amounts,
    check_schedule,
    graph_costs,
    queue_errors,
    reconcile,
)

# The summary may be shared. Do not copy exceptions from private receipts,
# command lines or API response bodies into it.
INVALID_RECEIPT = (OSError, ValueError, KeyError, IndexError, TypeError, StopIteration, AttributeError,
                   codex_ledger.CodexFailure)


def segments(graph):
    return [path for wave in graph["waves"] for path in wave["paths"]]


def _frontier_path(graph, name):
    """Keep the original assignment or selection separate from work actually executed."""
    if not graph.get("schedule"):
        return {}
    assignment = graph.get("assignments", {}).get(name, {})

    def reason(field):
        return next((row["reason"] for row in graph.get(field, ()) if row["parent"] == name), None)

    return dict(schedule=graph["schedule"], assigned_origin=assignment.get("origin"),
                assigned_tools=assignment.get("length"), candidate_reason=reason("candidates"),
                selected=int(name in graph.get("selected", ())), winner_reason=reason("winners"))


def _failed_frontier(graph, unfinished):
    """Audit closed waves and the parent choices made before the failing wave began."""
    from evaluation.workloads.common.sampling.rollout import audit_frontier
    audit_frontier(graph, partial=True)
    if not unfinished:
        return
    waves, strategy = graph["waves"], graph["strategy"]
    if strategy == "rollout-tvcache" and graph["schedule"] in flash.FOUR_WAY:
        if "sources" in graph:
            check(len(graph["requests"]) == len(waves), "extra failed TVCache verification")
            jobs = [(f"t{i}", None) for i in range(4)]
        else:
            check(len(graph["requests"]) == len(waves) + 1, "missing failed TVCache request")
            jobs = [(f"s{len(waves)}", None)]
    elif strategy == "rollout-tvcache":
        check(len(waves) < 2, "extra failed TVCache wave")
        jobs = [(f"t{i}", None) for i in (range(2, 8) if waves else range(2))]
    elif strategy == "rollout-patr":
        check(len(waves) < 4 and len(graph["winners"]) == len(waves), "no parent for failed PaTR wave")
        parent = graph["winners"][-1]["parent"] if waves else None
        jobs = [(f"g{len(waves)}p{i}", parent) for i in range(4)]
    elif graph["schedule"] == flash.DESIGNED and not waves:
        jobs = [("natural", None)]
    elif graph["schedule"] == flash.DESIGNED and (len(waves) == 1 or waves[-1]["paths"][0]["save"]):
        jobs = [(f"trunk{len(waves)-1}", waves[-1]["paths"][0]["save"])]
    elif not waves or waves[-1]["paths"][0]["save"]:
        jobs = [(f"trunk{len(waves)}", waves[-1]["paths"][0]["save"] if waves else None)]
    else:
        check(len(waves[-1]["paths"]) == 1 and graph["selected"], "extra failed BPO wave")
        jobs = bpo_children(graph["schedule"], graph["selected"])
    check([(p["id"], p["parent"]) for p in unfinished["paths"]] == jobs, "wrong failed frontier parents")


def _check_failed_owners(graph, paths, events):
    """A child may start only from an actually saved and retired parent, even on failure."""
    limits, owners, saved, retired = graph["limits"], set(), {}, {}
    released = set()
    for event in events:
        name, kind = event["branch_id"], event["kind"]
        if kind == "RELEASE":
            check(name in retired and name not in released and saved[name] == event["snapshot_id"],
                  "wrong failed VM release")
            released.add(name)
        if kind in ("RETAIN", "RELEASE"):
            continue
        parent = paths[name]["parent"]
        if kind in ("START", "FORK"):
            check(name not in owners and kind == ("FORK" if parent else "START"), "wrong failed VM entry")
            if parent:
                check(parent in retired and parent in saved and parent not in released
                      and retired[parent] <= event["start_ns"], "missing failed VM parent")
                if "end_ns" in event:
                    check(event["parent_branch_id"] == event["checkpoint_id"] == parent
                          and event["snapshot_id"] == saved[parent], "wrong failed VM parent")
            elif "end_ns" in event:
                check(event["resolver_options"] == limits["resolver_options"], "wrong failed VM environment")
                if flash.maven_graph(graph):
                    check(event["shell_limit"] == limits["process_limit"]
                          and event["shell_env_id"] == identity(limits["shell_env"]), "wrong failed VM environment")
                else:
                    check("shell_limit" not in event and "shell_env_id" not in event, "wrong failed VM environment")
            if "end_ns" in event:
                owners.add(name)
            continue
        check(name in owners and name not in retired, "failed operation outside live VM")
        if kind == "SNAPSHOT" and "end_ns" in event:
            check(name not in saved and paths[name]["save"] == event["checkpoint_id"] == name,
                  "unmatched failed checkpoint")
            saved[name] = event["snapshot_id"]
        if kind == "RETIRE" and "end_ns" in event:
            retired[name] = event["end_ns"]
    check(all(p["id"] in retired and bool(p["save"]) == (p["id"] in saved) for p in segments(graph)),
          "unclosed prior wave")


def verify_errors(graph, entries):
    """An unanswered turn must exhaust the same prompt in the current attempt."""
    errors = graph.get("errors", {})
    check(errors.keys() == {name for name, why in graph["endings"].items() if why == "provider_error"},
          "unreported provider stop")
    start = max(i for i, row in enumerate(entries) if row["event"] == "catalog")
    requests = defaultdict(list)
    unresolved = {}
    for row in entries[start:]:
        if row["event"] == "reserve":
            requests[row["request_id"]].append(row)
        if row["event"] == "unknown":
            unresolved[row["reservation"]] = row
    for name, error in errors.items():
        key = f"{name}-{len(graph['turns'][name])+1}"
        attempts = requests[key]
        statuses = [unresolved.get(a["index"], {}).get("status", "missing") for a in attempts]
        # Only the historical JSON ledger omitted the statuses field.
        if "statuses" not in error:
            allowed = (None, 200, 429, 500, 502, 504) if "decision_format" in entries[start] else (200,)
            check(len(statuses) == 5 and all(code in allowed for code in statuses)
                  and all(a["prompt_sha256"] == error["prompt_sha256"] for a in attempts),
                  "expected five failed requests for the same prompt")
        check(error["request_id"] == key and terminal_failure(statuses) and statuses == error.get("statuses", statuses)
              and error["reservations"] == [a["index"] for a in attempts]
              and all(a["prompt_sha256"] == error["prompt_sha256"] for a in attempts),
              "provider stop without an explicit rejection or exhausted retries")
    issued = {t["inference"]["request_id"] for seq in graph["turns"].values() for t in seq if "reuse" not in t}
    check(requests.keys() == issued | {e["request_id"] for e in errors.values()}, "unreported request")


def _failed_references(folder, raw, paths):
    """Reconstruct legitimate reuse, even when the last TOOL never returned."""
    from evaluation.workloads.common.graphs import shared_tree
    from evaluation.workloads.common.sampling import design, shared
    from evaluation.workloads.tasks.c4.frontier import validate_path

    prior = shared.previous(raw, folder.parent.parent / "sample")
    donors, pool = shared.sources(raw, prior)
    check(raw["donors"] == donors, "changed failed donor digests")
    refs, histories = {}, {None: []}
    requests = raw.get("requests", [])
    designed = raw.get("schedule") == flash.DESIGNED
    for p in paths:
        name, parent = p["id"], p["parent"]
        history = histories[name] = histories[parent].copy()
        donor, depth = None, 0
        if designed and raw["strategy"] == shared.BPO and name.startswith("trunk"):
            donor = design.natural(raw)
            depth = len(donor["ops"]) - 1
        elif raw["strategy"] == shared.PATR:
            choices = shared.continuations(pool, history)
            slot = int(name.split("p")[1])
            if slot < len(choices):
                donor = choices[slot]
                depth = len(donor["origins"])
        elif raw["strategy"] == shared.TV:
            i = int(name[1:])
            if name.startswith("s"):
                plan = (design.tv_plan(raw, pool, i) if designed else
                        shared_tree.plan(shared.pool_rows(pool), task=raw["task"], attempts=requests[:i]))
                check(requests[i] == plan["request"], "changed failed TVCache request")
                donor = pool.get(requests[i]["source"])
                depth = requests[i]["depth"]
            else:
                if i == 0:
                    plan = (design.tv_plan(raw, pool, len(requests)) if designed else
                            shared_tree.plan(shared.pool_rows(pool), task=raw["task"], attempts=requests))
                    check(plan["sources"] == raw["sources"], "changed failed TVCache selection")
                donor = pool[raw["sources"][i]]
                depth = len(donor["ops"]) - 1
        tools = shared.tools(p)
        turns = raw["turns"].get(name, [])
        for i, turn in enumerate(turns):
            n = len(history)
            check(turn["stage"] == shared.stage(history) and turn["hint"] is None and turn["adopt"] is False,
                  "changed interrupted pilot request")
            if donor and n < depth and (raw["strategy"] == shared.TV or donor["ops"][:n] == history):
                source = donor["ops"][n]
                check("inference" not in turn and turn.get("reuse") == shared.reference(donor, n)
                      and turn["role"] == source.get("role", "submit"), "changed failed reuse origin")
                refs[name, i] = source
                # Keep the first divergent TOOL itself as failure evidence.
                if i < len(tools) and i + 1 < len(turns):
                    if designed and name.startswith(("s", "trunk")):
                        check(shared.public_op(raw, tools[i]) == source, "continued beyond raw divergence")
                    elif raw["strategy"] == shared.TV:
                        shared.checked_step(raw, tools[i], source)
            else:
                check("reuse" not in turn and "inference" in turn, "reuse beyond failed source prefix")
            if i < len(tools):
                history.append(shared.public_op(raw, tools[i]))
        if raw["task"] == "c4":
            validate_path(history)
        if name.startswith("s") and len(raw["waves"]) > int(name[1:]):
            entry = shared.supplement(raw, p)
            if len(entry["ops"]) > 2:
                pool[entry["id"]] = entry
    return refs


def _failed_trace(folder, label, spec, records, ledger, expected):
    """Match the interrupted VM log to metered decisions and actual shell responses."""
    from evaluation.workloads.runner.events import wait
    from evaluation.workloads.runner.engine import observable
    from evaluation.workloads.runner.vm.transport import _diagnostics

    trace_file, event_file = folder / "partial.json", folder / "failed-events.json"
    partial, events = read(trace_file), read(event_file)
    raw, unfinished = partial["graph"], partial["unfinished_wave"]
    epcc = ledger[0]["event"] == "catalog"
    if epcc:
        check_binding(raw, expected)
    schedule = raw.get("schedule")
    shared = schedule in flash.FOUR_WAY
    if schedule:
        check((shared or schedule == flash.MAVEN_SCHEDULE) and "progress" not in raw
              and not any(e["kind"] == "SCORE" for e in events), "unexpected intermediate scoring")
        _failed_frontier(raw, unfinished)
    cfg = ledger[0]["configuration" if epcc else "cfg"]
    check(raw["origin"] == (flash.ORIGIN if epcc else "codex-cli") and raw["task"] + "-" + raw["strategy"] == label
          and raw["input"] == recorded_workload(raw) and raw["contract"] == identity(spec)
          and (epcc or ledger[0]["event"] == "start") and cfg == raw["provider"],
          "wrong partial trajectory")
    paths = segments(raw) + (unfinished["paths"] if unfinished else [])
    by_name = {p["id"]: p for p in paths}
    check(len(paths) == len(by_name) and raw["turns"].keys() <= by_name.keys(), "wrong partial paths")
    if schedule:
        _check_failed_owners(raw, by_name, events)
    reuse = _failed_references(folder, raw, paths) if shared and paths else {}
    metered = Counter(identity(flash.metadata(e) if epcc else e["meta"]) for e in ledger if e["event"] == "receipt")
    decisions = Counter(identity(t["inference"]) for ts in raw["turns"].values() for t in ts
                        if not shared or "reuse" not in t)
    check(decisions <= metered, "unmetered partial decision")
    catalog = {}
    if "catalog_digest" in raw:
        catalog = suggestions(raw["waves"][0]["paths"], raw["turns"], schedule=schedule)
        check(identity(catalog) == raw["catalog_digest"], "changed partial suggestions")
    feedback = {f["event"]: f for f in records}
    fixed = dict(ARTIFACT=spec["artifact"], VERIFY=spec["verify"], SCORE=spec["check"])
    journal = folder / "dispatch.jsonl"
    require_dispatch = raw.get("protocol") == PROTOCOL or raw.get("scope") in FORK_SCOPES
    dispatch = {}
    if require_dispatch:
        sent = rollout.rows(journal) if journal.exists() else []
        check([d["event"] for d in sent] == [e["event_id"] for e in events
              if e["kind"] in ("TOOL", *fixed) and "before" in e], "unpaired failed dispatch")
        dispatch = {d["event"]: d for d in sent}
    issued, completed, passed = Counter(), Counter(), Counter()
    indexed, ids, failed_tools = defaultdict(list), set(), 0
    for event in events:
        name, kind = event["branch_id"], event["kind"]
        check(name in by_name, "unknown branch in failed VM events")
        if kind in ("RETAIN", "RELEASE"):
            continue
        eid = event["event_id"]
        check(eid not in ids, "duplicate failed VM event")
        ids.add(eid)
        if kind in ("START", "FORK", "RETIRE", "SNAPSHOT"):
            continue
        check(kind in ("WAIT", "TOOL", *fixed) and event["index"] == len(indexed[name]),
              "invalid failed VM operation order")
        indexed[name].append(event)

    pilot = epcc and "batch_id" in expected[0]
    histories = {None: []}
    outcomes = dict(SCORE={}, VERIFY={})
    path_rows, lineage = [], {None: 0}
    for name, path in by_name.items():
        ops, log = path["ops"], indexed[name]
        before = issued["TOOL"], completed["TOOL"], failed_tools
        artifact = None
        check(len(ops) <= len(log) <= len(ops) + 1, "partial operation count mismatch")
        turns, n, pending = raw["turns"].get(name, []), 0, None
        prefix = []
        history = histories[name] = histories[path["parent"]].copy()
        attempts = sum(item.get("role") == "attempt" for item in history)
        interrupted = path.get("interrupted")
        for i, event in enumerate([*log, None]):
            # Reused decisions have no model WAIT. Submission may be the very
            # last decision, including before a cancelled terminal check.
            if (name, n) in reuse:
                check(not pending, "unpaired failed reuse")
                turn = turns[n]
                n += 1
                if turn["role"] == "submit":
                    check(n == len(turns), "changed reused submission")
                else:
                    pending = turn
            if event is None:
                break
            kind, eid = event["kind"], event["event_id"]
            op = ops[i] if i < len(ops) else None
            check((op is not None and op["kind"] == kind) or
                  (op is None and "end_ns" not in event), "partial event mismatch")
            if kind == "WAIT":
                check(not pending and n < len(turns) and "inference" in turns[n]
                      and op == wait(turns[n]["inference"], n + 1),
                      "partial wait without decision")
                turn = turns[n]
                n += 1
                check(turn["inference"]["request_id"] == f"{name}-{n}", "changed partial decision path")
                offer = hint(catalog, prefix, name=name) if name not in ("t0", "t1") else None
                check(turn["hint"] == (identity(offer) if offer else None)
                      and (not turn["adopt"] or offer and turn["role"] != "submit"),
                      "changed partial suggestion")
                if pilot:
                    # Even if the last command never returned, its input is
                    # reproducible from earlier replies on this parent chain.
                    stage = min(4, attempts + 1) if shared else milestone(raw["strategy"], name, attempts)
                    branch = (shared and name.startswith("s")
                              and n == raw["requests"][int(name[1:])]["depth"] + 1)
                    query = flash.prompt(spec, history, stage, None, offer, shell_policy=raw.get("shell_policy"),
                                         scope=raw.get("scope"), protocol=raw.get("protocol"), schedule=schedule,
                                         task=raw["task"], branch=branch)
                    check(turn["stage"] == stage and turn["inference"]["prompt_sha256"] == identity(query)
                          and turn["inference"]["body_sha256"] == identity(
                              flash.payload(query, native=raw.get("native", False))),
                          "changed interrupted pilot request")
                if turn["role"] == "submit":
                    check(n == len(turns) and turn["inference"]["response_sha256"] == identity(dict(submit=True)),
                          "changed submission")
                else:
                    pending = turn
                continue
            check((kind == "TOOL") == bool(pending), "missing or extra failed tool decision")
            if "before" in event:
                issued[kind] += 1
            record = feedback.pop(eid, None)
            if record is None:
                check(op is None and "feedback_id" not in event and "exit_code" not in event,
                      "missing completed VM feedback")
                if "interrupted_sha256" not in event:
                    check(not require_dispatch or "before" not in event, "missing interrupted dispatch evidence")
                    continue  # Historical failures retained only the decision digest.
                check("before" in event and interrupted
                      and interrupted["event"] == eid and interrupted["kind"] == kind
                      and interrupted["timeout"] == 900 and interrupted["stdin"] == ""
                      and identity(interrupted) == event["interrupted_sha256"],
                      "changed interrupted dispatch")
                diagnostic = interrupted["shell_diagnostics"]
                check(diagnostic is None or _diagnostics(diagnostic) is not None, "invalid shell diagnostics")
                cmd = interrupted["command"]
                interrupted = None
            else:
                check("interrupted_sha256" not in event, "unexpected feedback for interrupted dispatch")
                cmd, result = record["command"], record["actual"]
                view = observable(result, command=cmd, verbatim=True)
                if raw.get("protocol") == PROTOCOL:
                    from evaluation.workloads.common.replay.replay import check_capture
                    check_capture(view, schedule=schedule, task=raw["task"])
                    if shared and raw["task"] == "c4" and kind == "TOOL":
                        from evaluation.workloads.tasks.c4.frontier import validate
                        validate(op or dict(command=cmd, feedback=view, c4_frontier=view.get("c4_frontier")))
                    if raw.get("scope") == "c4-fork" and kind == "TOOL":
                        check(type(view.get("c4_scripts")) is int and 0 <= view["c4_scripts"] <= 3
                              and (op is None or op.get("c4_scripts") == view["c4_scripts"]),
                              "changed C4 script evidence")
                check("before" in event and record["branch"] == name and record["expected"] is None
                      and event["exit_code"] == result["exit_code"] and event["feedback_id"] == identity(view)
                      and (re.fullmatch("[a-f0-9]{64}", view["shell_state_id"] or "")
                           or shared and op is None and view["timed_out"] is True), "changed failed feedback")
                if op is not None:
                    check(op["command"] == cmd and op["expected"] == event["feedback_id"] and op["feedback"] == view
                          and op["timeout"] == 900 and op["stdin"] == "", "changed partial operation")
            if require_dispatch:
                check(dispatch.pop(eid, None) == dict(event=eid, branch=name, kind=kind, command=cmd,
                                                      timeout=900, stdin=""), "changed failed dispatch")
            if kind == "TOOL":
                answer = dict(adopt=True) if pending["adopt"] else dict(role=pending["role"], command=cmd)
                if pending["adopt"]:
                    offer = hint(catalog, prefix, name=name)
                    check(offer and name not in ("t0", "t1") and pending["hint"] == identity(offer)
                          and offer["command"] == cmd and pending["role"] == offer["role"],
                          "changed partial adoption")
                matched = (reuse[name, n - 1]["command"] == cmd if "reuse" in pending
                           else pending["inference"]["response_sha256"] == identity(answer))
                check(matched and (op is None or op["role"] == pending["role"]), "changed failed tool")
                if op is not None:
                    prefix.append(action_key(op))
                    if pilot:
                        history.append(observation(op, open_ended=True))
                        attempts += op["role"] == "attempt"
                pending = None
                if record is None:
                    continue
                failed_tools += int(result["exit_code"] != 0)
            else:
                check(cmd == fixed[kind], "changed failed delivery check")
                if op is None:
                    continue  # The checker itself may have aborted after returning partial output.
                if kind in outcomes:
                    score = verdict(result)
                    check(name not in outcomes[kind] and event["passed"] == int(score["passed"])
                          and (kind != "VERIFY" or i and ops[i-1]["kind"] == "ARTIFACT"),
                          "invalid partial delivery score")
                    outcomes[kind][name] = score
                    if pilot and kind == "SCORE":
                        history.append(dict(progress=score))
                    passed[kind] += int(score["passed"])
                elif kind == "ARTIFACT":
                    value = view["stdout"].strip()
                    check(re.fullmatch(r"[a-f0-9]{64}|ABSENT", value), "invalid partial artifact")
                    artifact = int(value != "ABSENT")
            completed[kind] += 1
        check(interrupted is None, "unmatched interrupted dispatch")
        check(n == len(turns), "unmatched partial decisions")
        sent, done = issued["TOOL"] - before[0], completed["TOOL"] - before[1]
        parent = path["parent"]
        lineage[name] = lineage[parent] + done
        submitted = turns and turns[-1]["role"] == "submit"
        submit = turns[-1].get("inference", {}) if submitted else {}
        score = outcomes["VERIFY"].get(name, {})
        evidence = _frontier_path(raw, name)
        if shared:
            evidence.update(reused=sum("reuse" in t for t in turns), supplement=int(name.startswith("s")))
        if pilot and raw["task"] == "maven":
            evidence.update(maven_columns([op for op in ops if op["kind"] == "TOOL"]))
        path_rows.append(dict(graph=label, branch=name, parent=parent, decisions=n, dispatched_tools=sent,
                              completed_tools=done, missing_tool_feedback=sent-done, failed_tools=failed_tools-before[2],
                              hints=sum(t["hint"] is not None for t in turns), adopted=sum(t["adopt"] for t in turns),
                              tools_before_submit=lineage[name] if submitted else None,
                              submit_prompt_tokens=submit.get("prompt_tokens"),
                              submit_output_tokens=submit.get("completion_tokens"), artifact_present=artifact,
                              score=score.get("score"), passed=score.get("passed"), **evidence))
    check(not dispatch and not feedback and raw.get("progress", {}) == outcomes["SCORE"]
          and raw["scores"] == outcomes["VERIFY"],
          "unmatched failed receipt or score")
    return dict(failed_events_sha256=rollout.digest(event_file), partial_sha256=rollout.digest(trace_file),
                event_rows=len(events), feedback_rows=len(records), observed_paths=len({r["branch"] for r in records}),
                partial_paths=len(paths), decisions=decisions.total() + len(reuse),
                **(dict(reused=len(reuse)) if shared else {}),
                unapplied_decisions=metered.total()-decisions.total(),
                dispatched_tools=issued["TOOL"], missing_tool_feedback=issued["TOOL"]-completed["TOOL"],
                completed_tools=completed["TOOL"], failed_tools=failed_tools, artifacts=completed["ARTIFACT"],
                scored=completed["SCORE"], passed_scores=passed["SCORE"], verified=completed["VERIFY"],
                passed=passed["VERIFY"]), path_rows


def failed_rows(base, label, completed, groups, *, paths=None, expected=None):
    """Count issued calls separately from operations with verified feedback."""
    u = base / "upstream"
    task = label.split("-")[0]
    spec = task_spec(task)
    attempts = sorted((u / "failed").glob(label + "-*"), key=lambda p: int(p.name.rsplit("-", 1)[1]))
    if not attempts:
        return
    check(len(groups) == len(attempts) + int(completed), "missing failed-attempt catalog")
    traced = "cli_calls" in groups[0] or groups[0].get("decision_format") == flash.FORMAT
    if traced:
        ledger = rollout.rows(u / "costs" / (label + ".jsonl"))
        if expected is None and groups[0].get("decision_format") == flash.FORMAT:
            expected = expected_registration(base, flash=True)
    work = (rollout_workload(task) if expected and expected[0].get("protocol") and
            guest_size(expected[0]) == ROLLOUT_GUEST else workload(task))
    for i, folder in enumerate(attempts):
        failed = read(folder / "result.json")
        check(folder.name == label + "-" + str(i+1) and failed["status"] == "FAIL"
              and failed["variant"] == "A" and failed["build_id"] == rollout.BUILDS["A"]
              and failed["backend"] == "agentenv-upstream"
              and read(folder / "request.json")["workload"] == work, "wrong failed sample")
        clean(failed)
        feedback = folder / "feedback.jsonl"
        events = rollout.rows(feedback) if feedback.exists() else []
        check(len({e["event"] for e in events}) == len(events), "duplicate failed feedback")
        group = {k: v for k, v in groups[i].items() if k != "start"}
        group.update(phase=failed["failure_phase"],
                     provider_error=int(any(k in failed["error"] for k in ("AgentProviderError", "CodexFailure"))),
                     cancelled=int("CancelledError" in failed["error"]),
                     feedback_sha256=rollout.digest(feedback) if feedback.exists() else None,
                     result_sha256=rollout.digest(folder / "result.json"))
        if traced and failed["rollout_started"]:
            end = groups[i+1]["start"] if i + 1 < len(groups) else len(ledger)
            totals, details = _failed_trace(folder, label, spec, events, ledger[groups[i]["start"]:end], expected)
            if paths is not None:
                paths.extend(dict(attempt=i+1, **p) for p in details)
            yield dict(**group, **totals)
            continue
        if traced:
            check(not events and not (folder / "partial.json").exists() and not (folder / "failed-events.json").exists()
                  and not (folder / "dispatch.jsonl").exists(),
                  "unexpected failed VM activity")
        tools = [e for e in events if e["command"] not in (spec["check"], spec["artifact"], spec["verify"])]
        # Identical SCORE/VERIFY commands are distinguished by the preceding
        # ARTIFACT on the same path, even if other VMs interleave their calls.
        latest = {}
        verified = []
        for event in events:
            branch, cmd = event["branch"], event["command"]
            if cmd == spec["verify"] and latest.get(branch) == spec["artifact"]:
                verified.append(verdict(event["actual"]))
            latest[branch] = cmd
        yield dict(**group, observed_paths=len(latest), completed_tools=len(tools),
                   failed_tools=sum(e["actual"]["exit_code"] != 0 for e in tools),
                   verified=len(verified), passed=sum(v["passed"] for v in verified))


def prefix_rows(label, source, frozen):
    """Assign only surplus operations to the hints actually visible on each trace.

    Trace order is fixed by fold(). An identical edge consumes its first logical
    copy physically. Further copies can come from both hinted and blind traces.
    """
    tv = source["strategy"] == "rollout-tvcache"
    logical = segments(source)
    if tv and source.get("schedule") in flash.FOUR_WAY:
        from evaluation.workloads.common.graphs import shared_tree
        from evaluation.workloads.common.sampling.shared import canonical_ops
        check([dict(id=p["id"], ops=canonical_ops(source, p)) for p in source["waves"][-1]["paths"]]
              == shared_tree.expand(frozen["waves"]), "different TVCache source after compilation")
    elif tv:
        original = {p["id"]: [action_key(o) for o in p["ops"] if o["kind"] != "WAIT"] for p in logical}
        unfolded = {p["id"]: [action_key(o) for o in p["ops"]] for p in expand(frozen["waves"])}
        check(original == unfolded, "different logical actions after offline compilation")
    turns = {name: [t for t in seq if t["role"] != "submit"] for name, seq in source["turns"].items()}
    children = defaultdict(Counter)
    for i, wave in enumerate(frozen["waves"]):
        for path in wave["paths"]:
            children[path["parent"]][i] += 1
    rows, depths = [], {None: (0, 0)}
    for i, wave in enumerate(frozen["waves"], 1):
        for path in wave["paths"]:
            name = path["id"]
            prior_tools, prior_ops = depths[path["parent"]]
            tools = ops = blind = shown = fixed = 0
            traces = path["traces"] if tv else [name]
            for op in path["ops"]:
                if op["kind"] == "WAIT":
                    continue
                ops += 1
                if op["kind"] == "TOOL":
                    for trace in traces[1:]:
                        if turns[trace][prior_tools + tools]["hint"] is None:
                            blind += 1
                        else:
                            shown += 1
                    tools += 1
                else:
                    fixed += len(traces) - 1
            depths[name] = prior_tools + tools, prior_ops + ops
            rows.append(dict(graph=label, digest=frozen["digest"], node=name, parent=path["parent"],
                             wave=i, saved=int(bool(path["save"])), tool_depth=prior_tools + tools,
                             operation_depth=prior_ops + ops, successors=sum(children[name].values()),
                             same_wave_successors=max(children[name].values(), default=0),
                             logical_paths=len(traces) if tv else None, tools=tools, fixed=ops-tools,
                             merged_unhinted=blind, merged_visible=shown, merged_fixed=fixed))
    return rows


def maven_observations(actions):
    """Locate evidence by 1-based TOOL index. A log excerpt alone cannot prove a build."""
    found = dict(nonzero_tools=[], maven_failure_output=[], maven_success_output=[],
                 maven_clock_output=[], dated_listing_output=[], log_clock_output=[])
    for index, action in enumerate(actions, 1):
        value = action["feedback"]
        if value["exit_code"]:
            found["nonzero_tools"].append(index)
        text = value["stdout"] + "\n" + value["stderr"]
        for outcome in ("FAILURE", "SUCCESS"):
            if re.search(rf"(?m)^\[INFO\] BUILD {outcome}\s*$", text):
                found[f"maven_{outcome.lower()}_output"].append(index)
        if re.search(r"(?m)^\[INFO\] (?:Total time:\s+\d|Finished at: \d{4}-\d\d-\d\dT)", text):
            found["maven_clock_output"].append(index)
        if re.search(r"(?m)^[dl-][rwxstST-]{9}\s+\d+\s+\S+\s+\S+\s+\d+\s+[A-Z][a-z]{2}\s+\d+\s+\d\d:\d\d ", text):
            found["dated_listing_output"].append(index)
        if re.search(r"(?m)^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s", text):
            found["log_clock_output"].append(index)
    return found


def maven_columns(actions):
    return {key: " ".join(map(str, indices)) for key, indices in maven_observations(actions).items()}


def path_rows(label, source):
    """One row per actual sampling VM. Ancestor counts are shown separately."""
    bounds = dict(budget=sum(source["limits"]["stages"])) if "stages" in source["limits"] else {}
    paths = segments(source)
    catalog = (suggestions(paths[:2], source["turns"], schedule=source.get("schedule"))
               if source["strategy"] == "rollout-tvcache" and source.get("schedule") not in flash.FOUR_WAY else {})
    decisions, tools = {None: 0}, {None: 0}
    for path in paths:
        name, parent = path["id"], path["parent"]
        seq = source["turns"][name]
        actions = [o for o in path["ops"] if o["kind"] == "TOOL"]
        prefix = []
        how, origins = Counter(), []
        for turn, op in zip((t for t in seq if t["role"] != "submit"), actions, strict=True):
            if turn["hint"] is not None:
                offered = hint(catalog, prefix, name=name)
                check(offered and turn["hint"] == identity(offered), "unexpected visible prefix")
                origins.append("+".join(offered["origins"]))
                if turn["adopt"]:
                    check(op["command"] == offered["command"], "adoption changed command")
                    how["adopt"] += 1
                elif op["command"] == offered["command"]:
                    how["retyped"] += 1
                else:
                    how["changed"] += 1
            prefix.append(action_key(op))
        decisions[name] = decisions[parent] + len(seq)
        tools[name] = tools[parent] + len(actions)
        score = source["scores"].get(name)
        artifact = next((o["feedback"]["stdout"].strip() for o in path["ops"] if o["kind"] == "ARTIFACT"), None)
        check((score is None and artifact is None) or (score is not None and
              re.fullmatch(r"[a-f0-9]{64}|ABSENT", artifact or "")), "missing artifact status")
        submitted = seq and seq[-1]["role"] == "submit"
        if submitted and seq[-1]["hint"] is not None:
            offered = hint(catalog, prefix, name=name)
            check(offered and seq[-1]["hint"] == identity(offered), "unexpected submission hint")
            origins.append("+".join(offered["origins"]))
        evidence = _frontier_path(source, name)
        if source.get("schedule") in flash.FOUR_WAY:
            evidence.update(reused=sum("reuse" in t for t in seq), supplement=int(name.startswith("s")))
        if source.get("origin") == flash.ORIGIN and source["task"] == "maven":
            evidence.update(maven_columns(actions))
        yield dict(graph=label, branch=name, parent=parent, **bounds, prior_decisions=decisions[parent],
                   decisions=len(seq), lineage_decisions=decisions[name], tools=len(actions),
                   lineage_tools=tools[name], failed_tools=sum(o["status"] != 0 for o in prefix),
                   roles=" ".join(t["role"] for t in seq),
                   submit_output_tokens=seq[-1].get("inference", {}).get("completion_tokens") if submitted else None,
                   tools_before_submit=tools[name] if submitted else None,
                   artifact_present=int(artifact != "ABSENT") if artifact is not None else None,
                   hint_origins=" ".join(origins), catalog_digest=source.get("catalog_digest"),
                   hints=sum(t["hint"] is not None for t in seq), adopted=how["adopt"],
                   retyped=how["retyped"], changed=how["changed"],
                   prompt_tokens=sum(t["inference"]["prompt_tokens"] for t in seq if "inference" in t),
                   completion_tokens=sum(t["inference"]["completion_tokens"] for t in seq if "inference" in t),
                   error_reservations=len(source.get("errors", {}).get(name, {}).get("reservations", [])),
                   progress=source.get("progress", {}).get(name, {}).get("score"),
                   decision=path.get("decision"), ending=source["endings"].get(name),
                   checks=len(score["checks"]) if score else None, score=score["score"] if score else None,
                   passed=int(score["passed"]) if score else None, artifact=artifact, **evidence)


def sample_counts(g, paths):
    totals = dict(sample_tools=sum(p["tools"] for p in paths), failed_tools=sum(p["failed_tools"] for p in paths),
                  terminals=len(g["scores"]), passed=sum(v["passed"] for v in g["scores"].values()))
    if g.get("schedule"):
        totals.update(schedule=g["schedule"], assigned_paths=sum(bool(p["assigned_tools"]) for p in paths),
                      assigned_tools=sum(p["assigned_tools"] or 0 for p in paths),
                      candidates=len(g.get("candidates", ())), selected=len(g.get("selected", ())),
                      winners=len(g.get("winners", ())),
                      score_ops=sum(o["kind"] == "SCORE" for p in segments(g) for o in p["ops"]))
        check(not totals["score_ops"] and all(p["hints"] <= (p["assigned_tools"] or 0) for p in paths),
              "unexpected frontier scoring or advice")
    if g.get("schedule") in flash.FOUR_WAY:
        totals.update(reused=sum(p["reused"] for p in paths),
                      supplements=len(g.get("requests", [])),
                      supplement_tools=sum(p["tools"] for p in paths if p["supplement"]))
    return totals


def counts(g, paths, nodes):
    sums = sample_counts(g, paths)
    shared = g.get("schedule") in flash.FOUR_WAY
    # Keep every supplement in the sample denominator. Its two terminal
    # operations and autonomous tools are absent from the replay graph.
    extras = sums.get("supplements", 0)
    sums.update({k: sum(p[k] for p in paths) for k in ("hints", "adopted", "retyped", "changed")})
    sums.update({k: sum(n[k] for n in nodes) for k in ("merged_unhinted", "merged_visible", "merged_fixed")})
    physical = sum(n["tools"] for n in nodes)
    fixed = sum(o["kind"] in ("ARTIFACT", "VERIFY", "SCORE") for p in segments(g) for o in p["ops"])
    replay_fixed = sum(n["fixed"] for n in nodes)
    natural = [p for p in paths if p["branch"] == "natural"]
    if natural:
        sums.update(discovery_tools=natural[0]["tools"], discovery_fixed=2)
    check(sums["sample_tools"] == physical + sums["merged_visible"] + sums["merged_unhinted"]
          + sums.get("supplement_tools", 0) + sums.get("discovery_tools", 0)
          and fixed == replay_fixed + sums["merged_fixed"] + 2 * (extras + len(natural)),
          "inconsistent operation totals")
    ends = Counter(g["endings"].values())
    saves, forks = sum(n["saved"] for n in nodes), sum(n["parent"] is not None for n in nodes)
    complete = {
        "rollout-bpo": (saves, forks, len(g["endings"])) == (
            (1, 2, 2) if g.get("scope") in FORK_SCOPES else (3, 9, 7)),
        "rollout-tvcache": len(g["endings"]) == (4 + extras if shared else 8),
        "rollout-patr": len(g["waves"]) == 4 and saves == 9 and forks == 12 and ends["prune"] == 3,
    }[g["strategy"]]
    if g.get("schedule"):
        if g["strategy"] == "rollout-bpo":
            n = len(bpo_children(g["schedule"], g["selected"]))
            check(saves == sums["candidates"] and forks == saves + n
                  and ends["submitted"] == len(natural) + 1 + n, "wrong BPO candidate totals")
            complete = n == 4 if shared else sums["selected"] == 3
        elif g["strategy"] == "rollout-patr":
            check(saves == sums["winners"] == len(g["waves"]) - 1 and forks == 4 * saves
                  and ends["submitted"] + ends["prune"] == 4 + 3 * saves, "wrong single-winner totals")
            complete = saves == 3
    exhaustion = dict(exhausted=ends["budget"]) if "stages" in g["limits"] else {}
    return dict(complete=int(complete and not ends["provider_error"]), replay_tools=physical,
                sample_fixed=fixed, replay_fixed=replay_fixed, **sums,
                roots=sum(n["parent"] is None for n in nodes), saves=saves, forks=forks,
                submitted=ends["submitted"], **exhaustion, pruned=ends["prune"],
                provider_errors=ends["provider_error"],
                distinct_artifacts=len({p["artifact"] for p in paths if p["artifact"] not in (None, "ABSENT")}))


def audit(base, label, entries, groups, *, expected, before_freeze=False, codex=False, epcc=False, stability=None):
    u = base / "upstream"
    folder, ledger = u / "sample" / label, u / "costs" / (label + ".jsonl")
    if before_freeze:
        g, result = upstream_sample(base, label)
    else:
        g, frozen, result = sample(base, label)
        check((base / "frozen" / (label + ".json")).read_bytes() == canonical(frozen) + b"\n",
              "noncanonical export")
    if epcc:
        check_binding(g, expected)
    if g.get("schedule") in flash.FOUR_WAY:
        from evaluation.workloads.common.sampling.shared import check_sources, previous
        check_sources(g, previous(g, folder.parent))
    if g.get("schedule") == flash.DESIGNED:
        from evaluation.workloads.common.sampling.design import check_journal
        check_journal(folder, g, result)
    physical_paths(folder, g, result)
    if codex or epcc:
        check(g["origin"] == (flash.ORIGIN if epcc else "codex-cli") and not (folder / "graph.json").exists()
              and all(guest_size(v) == guest_size(g["input"]["spec"]) for v in result["evidence"]["vms"]),
              "wrong rollout trajectory or VM")
        costs = flash_costs(g, entries, groups) if epcc else codex_ledger.graph_costs(g, entries, groups)
    else:
        costs = graph_costs(g, entries, groups)
        verify_errors(g, entries)
    failures = list((u / "failed").glob(label + "-*"))
    check(len(groups) == 1 + len(failures), "unreported attempts")
    paths = list(path_rows(label, g))
    check(sum(p["decisions"] for p in paths) == costs["decisions"], "unmatched decision count")
    if before_freeze:
        return dict(sample_digest=g["digest"], sample_paths=len(paths), decisions=costs["decisions"],
                    **sample_counts(g, paths)), paths, []
    nodes = prefix_rows(label, g, frozen)
    if stability is not None and g.get("protocol") == PROTOCOL:
        from evaluation.workloads.common.replay.replay import preflight
        stability.extend(dict(graph=label, **item) for item in preflight(g))
    summary = dict(graph=label, digest=frozen["digest"], sample_digest=g["digest"],
                   catalog_digest=g.get("catalog_digest"), sample_failures=len(failures),
                   **counts(g, paths, nodes), elapsed_s=result["elapsed_ns"] / 1e9,
                   result_sha256=rollout.digest(folder / "result.json"), ledger_sha256=rollout.digest(ledger))
    if "presentation" in frozen:
        summary["presentation_digest"] = identity(frozen["presentation"])
    summary.update(costs)
    summary.update(sample_paths=len(paths), replay_paths=len(nodes),
                   branch_points=sum(n["successors"] > 1 for n in nodes),
                   no_fork=int(not any(n["successors"] > 1 for n in nodes)))
    return {k: round(v, 12) if k.endswith("_usd") and v is not None else v
            for k, v in summary.items()}, paths, nodes


def _rejected_usage(base, label, debit):
    """Report what the CLI printed. A rejected decision never refunds its reservation."""
    from evaluation.archive.workloads import codex_provider as cli
    path = base / "cli" / label / (str(debit["index"]) + ".json")
    if not path.exists():
        return {}
    receipt = cli.load_attempt(base, label, debit["index"], debit)
    detail = dict(receipt_sha256=identity(receipt), cli_exit=receipt["exit_code"],
                  reconnect_event=int(cli.reconnecting(receipt["stdout"])))
    try:
        rows = [json.loads(line) for line in receipt["stdout"].splitlines()]
        usage, = [row["usage"] for row in rows if row["type"] == "turn.completed"]
        inp, cached, out = cli.usage_counts(usage)
    except INVALID_RECEIPT:
        return detail
    return dict(**detail, reported_input_tokens=inp, reported_cached_input_tokens=cached, reported_output_tokens=out)


def _cli_ledger(base, label, entries, seen, schedule, row, errors):
    from evaluation.archive.workloads import codex_provider as cli

    groups = codex_ledger.reconcile(label, entries, cfg=cli.audit_config(base), seen=seen, schedule=schedule)
    reserved = {str(e["index"]) + ".json" for e in entries if e["event"] == "reserve"}
    check({p.name for p in (base / "cli" / label).glob("*.json")} <= reserved, "unbilled CLI invocation")
    codex_ledger.verify_failures(base, label, entries)
    observed = set()
    for event in entries:
        if event["event"] == "receipt":
            cli.verify_attempt(base, label, event["reservation"], event["meta"])
            if event["meta"]["model_observed"]:
                observed.add(event["meta"]["model_observed"])
        elif event["event"] == "unknown":
            debit = entries[event["reservation"]]
            errors.append(dict(graph=label, reservation=event["reservation"], reason=event["error"],
                               request_id=debit["request_id"], retry_after_ns=event["retry_after_ns"],
                               held_tokens=debit["tokens"], **_rejected_usage(base, label, debit)))
    row.update(codex_ledger.amounts(entries), max_inflight=max(g["max_inflight"] for g in groups),
               model_observed=" ".join(sorted(observed)))
    row.update({k: sum(g[k] for g in groups) for k in ("queued_ns", "backoff_ns", "retries")})
    return groups


def _offline(base):
    if any((base / name).exists() for name in (CODEX_REGISTRATION, FLASH_REGISTRATION)):
        from evaluation.workloads.isolation import require_offline
        require_offline()


def tables(base, *, quarantine_overflow=False, before_freeze=False, report_incomplete=False):
    """Keep the full denominator even when the batch stopped without a single graph."""
    upstream = base / "upstream"
    epcc = (base / FLASH_REGISTRATION).exists() or (base / "flash/probe.jsonl").exists()
    codex = not epcc and ((base / CODEX_REGISTRATION).exists() or (base / "cli/probe.jsonl").exists()
                          or any((upstream / "sample").glob("*/trajectory.json")))
    traced = codex or epcc
    try:
        expected = expected_registration(base, codex=codex, flash=epcc)
    except INVALID_RECEIPT:
        if not traced or not report_incomplete:
            raise
        # A broken scope cannot authorize a smaller denominator.
        expected = registration(codex=codex, flash=epcc)
    registered = None
    archived = None
    if traced or (base / "registration.json").exists() or (base / "registration-resume.json").exists():
        try:
            if (epcc and "batch_id" not in expected[0] and report_incomplete
                    and not before_freeze and not (base / "frozen").exists()
                    and not any((upstream / "sample").glob("*"))):
                # The retired transports are read-only evidence of failed runs.
                stored = read(base / FLASH_REGISTRATION)
                if canonical(stored) != canonical(expected):
                    fields = flash.config().keys() | {"require_reasoning_evidence", "feedback_rules_sha256"}
                    for name in flash.ARCHIVED:
                        rows = [{k: v for k, v in row.items() if k not in fields} | flash.config(archived=name)
                                for row in expected]
                        if canonical(stored) == canonical(rows):
                            expected, archived = rows, name
                            break
                    check(archived, "changed registration")
                else:
                    expected = check_registration(base, flash=True)
            elif codex and report_incomplete:
                from evaluation.archive.workloads.codex_provider import audit_config
                cfg = audit_config(base)
                expected = [{**r, **cfg} for r in expected]
                check(canonical(read(base / CODEX_REGISTRATION)) == canonical(expected), "changed registration")
            else:
                expected = check_registration(base, codex=codex, flash=epcc)
            registered = identity(expected)
        except INVALID_RECEIPT:
            if not traced or not report_incomplete:
                raise
    allowed = {r["graph"] for r in expected}
    sidecars = {r["task"] + ".input.json" for r in expected}
    labels = {p.stem for p in (base / "frozen").glob("*.json") if p.name not in sidecars}
    samples = {p.name for p in (upstream / "sample").glob("*")}
    costs = {p.stem for p in (upstream / "costs").glob("*.jsonl")}
    cli_calls = ({p.parent.name for p in (base / "cli").glob("*/*.json")} - {"probe"}) if codex else set()
    # Keep arbitrary filenames out of the gap report, even for foreign batches.
    unexpected = Counter()
    failed = set()
    for attempt in (upstream / "failed").glob("*"):
        name, _, suffix = attempt.name.rpartition("-")
        if attempt.is_dir() and name in allowed and suffix.isdigit():
            failed.add(name)
        else:
            check(report_incomplete, "unknown failed attempt")
            unexpected["failed"] += 1
    for source, actual in (("frozen", labels), ("sample", samples), ("costs", costs), ("cli", cli_calls)):
        if actual - allowed:
            check(report_incomplete, "unknown sample")
            unexpected[source] = len(actual - allowed)
    if before_freeze and not report_incomplete:
        check(registered and samples == costs == allowed, "missing registered upstream batch")
    elif not report_incomplete:
        check(labels == samples and costs == labels | failed, "missing sample or receipt")
    # A few pre-existing exports must never cause a report to call portable()
    # on the first available trajectory before the registered batch passes.
    if traced and labels and not before_freeze and not unexpected:
        _offline(base)
        raw = tables(base, before_freeze=True, report_incomplete=True)
        if not all(r["status"] == "sampled" for r in raw["manifest"]):
            check(report_incomplete, "incomplete upstream batch")
            for r in raw["manifest"]:
                if r["status"] == "sampled":
                    r["status"] = "blocked_batch"
            return raw

    seen, schedule = set(), []
    output = dict(sampling=[], paths=[], prefixes=[], stability=[], sampled_paths=[], failures=[], failed_paths=[], queue_errors=[], overflow=[],
                  rejected=[], rejected_paths=[], rejected_prefixes=[], probe=[],
                  unexpected=[dict(source=k, count=v) for k, v in unexpected.items()], manifest=[])
    probe_path = base / ("flash/probe.jsonl" if epcc else "cli/probe.jsonl")
    fields = (("provider", "model", "response_model", "thinking", "reasoning_effort", "decision_format") if epcc
              else ("provider", "model", "cli_version", "reasoning_effort"))
    if epcc and archived is None:
        fields += ("response_format", "format_sha256", "require_reasoning_evidence")
    ledger_check = partial(flash_ledger, archived=archived) if epcc else partial(_cli_ledger, base)
    probe_ok = False
    if traced and (costs or samples or failed or probe_path.exists()):
        from evaluation.archive.workloads.codex_provider import verify_probe
        # One independent format check precedes every VM. Its debits share the
        # same queue but are never included in any graph's charges.
        probe = {k: expected[0][k] for k in fields}
        output["probe"].append(probe)
        try:
            probe["ledger_sha256"] = rollout.digest(probe_path)
            entries = rollout.rows(probe_path)
            groups = ledger_check("probe", entries, seen, schedule, probe, output["queue_errors"])
            if epcc:
                check(len(groups) == 1 and not groups[0]["stopped"], "incomplete Flash probe")
                flash.verify_probe(base, archived=archived, native=probe.get("response_format") == "tool_calls")
            else:
                verify_probe(base)
            probe["status"] = "verified"
            probe_ok = True
        except INVALID_RECEIPT:
            probe["status"] = "invalid" if probe_path.exists() else "missing"
            if not report_incomplete:
                raise
    for entry in expected:
        label = entry["graph"]
        row = {k: entry[k] for k in ("task", "strategy", "graph", "input_digest")}
        row.update({k: entry[k] for k in ("scope", "batch_id", "shell_policy", "protocol", "native", "schedule")
                    if k in entry})
        row.update(registration_digest=registered, sample_digest=None, digest=None, status="missing")
        output["manifest"].append(row)
        if traced:
            row.update({k: entry[k] for k in (*fields, "http_concurrency")})
            if not registered:
                row.update(status="invalid_registration")
                continue
        if unexpected:
            row.update(status="invalid_inventory")
            continue
        if traced and not probe_ok and label in costs | samples | failed:
            row.update(status="invalid_probe")
            continue
        if label not in costs:
            if label in labels | samples | failed | cli_calls:
                row.update(status="missing_ledger")
            continue
        ledger = upstream / "costs" / (label + ".jsonl")
        try:
            entries = rollout.rows(ledger)
            if traced:
                groups = ledger_check(label, entries, seen, schedule, row, output["queue_errors"])
            else:
                groups, over = reconcile(label, entries, seen, quarantine_overflow=quarantine_overflow,
                                         schedule=schedule)
                row.update(amounts(entries))
                row.update({k: groups[-1].get(k) for k in (*THROTTLE, "max_inflight", "queued_ns",
                                                            "backoff_ns", "retries")})
                output["overflow"].extend(over)
                output["queue_errors"].extend(queue_errors(entries, groups))
        except INVALID_RECEIPT:
            if not report_incomplete:
                raise
            row.update(status="invalid_ledger")
            continue
        row.update(ledger_sha256=rollout.digest(ledger), attempts=len(groups))
        last = groups[-1]
        if label in failed:
            interrupted = []
            try:
                failures = list(failed_rows(base, label, label in samples, groups, paths=interrupted, expected=expected))
            except INVALID_RECEIPT:
                if not report_incomplete:
                    raise
                row.update(status="invalid_failed_attempt")
                continue
            output["failures"].extend(failures)
            output["failed_paths"].extend(interrupted)
            output["rejected"].extend(dict(f, reason="completion_tokens_exceeded")
                                      for f in failures if f.get("over_limit"))
        if label not in samples:
            row.update(status="failed" if label in failed and label not in labels else "missing_sample")
            continue
        # Only the last attempt supplies decisions. Historical debits remain
        # charged even when their graph could never pass this experiment's gate.
        if (not registered or row.get("http_concurrency") != HTTP_CONCURRENCY
                or last.get("over_limit") or last["stopped"]):
            row.update(status="rejected")
            output["rejected"].append(dict(row, reason="unregistered_or_invalid_attempt"))
            continue
        raw_only = before_freeze or label not in labels
        try:
            summary, paths, nodes = audit(base, label, entries, groups, expected=expected,
                                          before_freeze=raw_only, codex=codex, epcc=epcc, stability=output["stability"])
        except INVALID_RECEIPT:
            if not report_incomplete:
                raise
            row.update(status="invalid_sample_or_export")
            continue
        if raw_only:
            row.update(summary, status="sampled" if before_freeze else "missing_frozen")
            output["sampled_paths"].extend(paths)
            continue
        row.update({k: summary[k] for k in ("sample_digest", "digest", "sample_paths", "replay_paths",
                                            "complete", "no_fork", "decisions", "sample_tools", "failed_tools",
                                            "terminals", "passed")})
        row.update(status="frozen")
        if entry.get("schedule") in flash.FOUR_WAY:
            row.update({k: summary[k] for k in ("reused", "supplements", "supplement_tools")})
        if "presentation_digest" in summary:
            row["presentation_digest"] = summary["presentation_digest"]
        if traced:
            row.update(result_sha256=summary["result_sha256"], catalog_digest=summary["catalog_digest"])
        output["sampling"].append(summary)
        output["paths"].extend(paths)
        output["prefixes"].extend(nodes)
    try:
        check_schedule(schedule)
        check(not traced or schedule == sorted(schedule), "different sampling order")
    except ValueError:
        if not traced or not report_incomplete:
            raise
        for row in output["manifest"]:
            if row["status"] in ("sampled", "frozen", "missing_frozen", "failed"):
                row.update(status="invalid_schedule")
    return output


def prepare_freeze(base):
    """Verify the entire input batch before folding the first TVCache trace."""
    _offline(base)
    data = tables(base, before_freeze=True, quarantine_overflow=True)
    check(all(r["status"] == "sampled" for r in data["manifest"]), "incomplete upstream batch")
    if any((base / name).is_file() for name in (CODEX_REGISTRATION, FLASH_REGISTRATION)):
        return {r["graph"]: r["sample_digest"] for r in data["manifest"]}
    return [r["graph"] for r in data["manifest"]]


def _write_rows(stream, rows):
    columns = dict.fromkeys(k for row in rows for k in row)
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)


def verify_manifest(base, rows):
    """Compare the existing approval with a fresh audit of the original private receipts."""
    _offline(base)
    expected = StringIO(newline="")
    _write_rows(expected, rows)
    spec = check_registration(base, codex=(base / CODEX_REGISTRATION).is_file(),
                              flash=(base / FLASH_REGISTRATION).is_file())
    digest = identity(spec)
    check([r["graph"] for r in rows] == [e["graph"] for e in spec]
          and all(r["status"] == "frozen" and r["registration_digest"] == digest for r in rows)
          and (base / "audit/manifest.csv").read_bytes() == expected.getvalue().encode(),
          "rollout manifest differs from recomputed receipts")


def write_audit(base, output, *, quarantine_overflow=False):
    _offline(base)
    data = tables(base, quarantine_overflow=quarantine_overflow, report_incomplete=True)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    # Write the replay gate last so an interrupted report cannot approve a batch.
    for name, rows in data.items():
        if not rows:
            continue
        with (output / (name + ".csv")).open("x", newline="", encoding="utf-8") as stream:
            _write_rows(stream, rows)
    passed = sum(r["status"] == "frozen" for r in data["manifest"])
    total = len(data["manifest"])
    check(passed == total, f"rollout batch blocked ({passed}/{total} verified)")


def log4j_projection(base, *, diagnostics=False):
    from evaluation.workloads.common.replay.replay import LOG4J_CLOCKS, MAVEN_DIAGNOSTICS
    comparison_export(base, MAVEN_DIAGNOSTICS if diagnostics else LOG4J_CLOCKS)


def comparison_export(base, profile):
    """Recompile the entire verified fork with an explicit diagnostic comparison."""
    from evaluation.workloads.common.graphs.portable import _write, guest_projection, portable
    from evaluation.workloads.common.replay.replay import GUEST_FILES, LOG4J_CLOCKS, TOOL_DIAGNOSTICS

    _offline(base)
    inventory = profile in (GUEST_FILES, TOOL_DIAGNOSTICS)
    originals = approved(base, scope=None if inventory else "maven-fork")
    check(len(originals) == 1, "expected an engineering fork")
    original, = originals
    rows = tables(base)["manifest"]
    verify_manifest(base, rows)
    row, = rows
    if not inventory:
        check("protocol" not in row, "historical Log4j comparison only")
    raw, frozen, result = sample(base, original.stem)
    graph = guest_projection(raw, frozen, result, profile) if inventory else portable(raw, clock_profile=profile)
    check(graph["base_digest"] == row["digest"] == frozen["digest"]
          and graph["sample_digest"] == row["sample_digest"], "unexpected source digest")
    check("shell_limit" in graph or any(a.get("replay_expected") != b.get("replay_expected")
          for p, q in zip(segments(frozen), segments(graph), strict=True)
          for a, b in zip(p["ops"], q["ops"], strict=True)), "no extra diagnostic fields")
    # Keep the original graph and approval immutable. A repeat only verifies bytes.
    target = base / ("log4j" if profile == LOG4J_CLOCKS else profile)
    if "shell_limit" in graph:
        target = base / (profile + "-env")
    check(target.resolve() == target, "invalid output location")
    report = StringIO(newline="")
    label = "guest_profile" if inventory else "clock_profile"
    _write_rows(report, [dict(row, digest=graph["digest"], base_digest=frozen["digest"], **{label: profile})])
    manifest = target / "audit/manifest.csv"
    if target.exists():
        check(manifest.read_bytes() == report.getvalue().encode(), "changed engineering comparison")
    else:
        target.mkdir(mode=0o700)
        _write(graph, target / "frozen")
        manifest.parent.mkdir(mode=0o700)
        with manifest.open("xb") as stream:
            stream.write(report.getvalue().encode())
    path, = approved(target, scope=raw["scope"])
    check(read(path) == graph, "changed engineering projection")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--register", action="store_true", help="record expected inputs before sampling")
    parser.add_argument("--quarantine-overflow", action="store_true",
                        help="write over-budget samples only to rejected and overflow reports")
    args = parser.parse_args()
    if args.register == bool(args.output):
        parser.error("choose --register or a new report directory")
    try:
        if args.register:
            register(args.base, flash=True)
        else:
            write_audit(args.base, args.output, quarantine_overflow=args.quarantine_overflow)
    except ValueError as error:
        parser.exit(1, str(error) + "\n")
