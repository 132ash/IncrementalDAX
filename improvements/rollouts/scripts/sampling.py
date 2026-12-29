"""Audit raw upstream VM sessions, reconcile their own ledger and reproduce the frozen graphs."""
import argparse
from collections import Counter, defaultdict
import csv
import json
from functools import partial
from io import StringIO
from pathlib import Path
import re

from evaluation.workloads import codex_ledger, flash
from evaluation.workloads.inputs import workload
from evaluation.workloads.request_queue import HTTP_CONCURRENCY
from evaluation.workloads.rollout import action_key, hint, suggestions, terminal_failure, verdict
from evaluation.workloads.rollout_inventory import (
    CODEX_REGISTRATION, FLASH_REGISTRATION, approved, check_registration, register, registration,
)
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.policy import AGENT_TASKS
from evaluation.workloads.tasks.rollout import task_spec
from evaluation.workloads.trie import expand
from improvements.branching.scripts.provenance import physical_paths
from improvements.llm.scripts.provenance import clean, read, rollout, sample, upstream_sample
from .billing import flash_costs, flash_ledger, THROTTLE, amounts, check_schedule, graph_costs, queue_errors, reconcile

# The summary may be shared. Do not copy exceptions from private receipts,
# command lines or API response bodies into it.
INVALID_RECEIPT = (OSError, ValueError, KeyError, IndexError, TypeError, StopIteration, AttributeError,
                   codex_ledger.CodexFailure)


def segments(graph):
    return [path for wave in graph["waves"] for path in wave["paths"]]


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
    issued = {t["inference"]["request_id"] for seq in graph["turns"].values() for t in seq}
    check(requests.keys() == issued | {e["request_id"] for e in errors.values()}, "unreported request")


def _failed_trace(folder, label, spec, records, ledger):
    """Match the interrupted VM log to metered decisions and actual shell responses."""
    from evaluation.workloads.branching import wait
    from evaluation.workloads.runner.engine import observable

    trace_file, event_file = folder / "partial.json", folder / "failed-events.json"
    partial, events = read(trace_file), read(event_file)
    raw, unfinished = partial["graph"], partial["unfinished_wave"]
    epcc = ledger[0]["event"] == "catalog"
    cfg = ledger[0]["configuration" if epcc else "cfg"]
    check(raw["origin"] == (flash.ORIGIN if epcc else "codex-cli") and raw["task"] + "-" + raw["strategy"] == label
          and raw["input"] == workload(raw["task"]) and raw["contract"] == identity(spec)
          and (epcc or ledger[0]["event"] == "start") and cfg == raw["provider"],
          "wrong partial trajectory")
    paths = segments(raw) + (unfinished["paths"] if unfinished else [])
    by_name = {p["id"]: p for p in paths}
    check(len(paths) == len(by_name) and raw["turns"].keys() <= by_name.keys(), "wrong partial paths")
    metered = Counter(identity(flash.metadata(e) if epcc else e["meta"]) for e in ledger if e["event"] == "receipt")
    decisions = Counter(identity(t["inference"]) for ts in raw["turns"].values() for t in ts)
    check(decisions <= metered, "unmetered partial decision")
    catalog = {}
    if "catalog_digest" in raw:
        catalog = suggestions(raw["waves"][0]["paths"], raw["turns"])
        check(identity(catalog) == raw["catalog_digest"], "changed partial suggestions")
    feedback = {f["event"]: f for f in records}
    fixed = dict(ARTIFACT=spec["artifact"], VERIFY=spec["verify"], SCORE=spec["check"])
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

    outcomes = dict(SCORE={}, VERIFY={})
    path_rows, lineage = [], {None: 0}
    for name, path in by_name.items():
        ops, log = path["ops"], indexed[name]
        before = issued["TOOL"], completed["TOOL"], failed_tools
        artifact = None
        check(len(ops) <= len(log) <= len(ops) + 1, "partial operation count mismatch")
        turns, n, pending = raw["turns"].get(name, []), 0, None
        prefix = []
        for i, event in enumerate(log):
            kind, eid = event["kind"], event["event_id"]
            op = ops[i] if i < len(ops) else None
            check((op is not None and op["kind"] == kind) or
                  (op is None and "end_ns" not in event), "partial event mismatch")
            if kind == "WAIT":
                check(not pending and n < len(turns) and op == wait(turns[n]["inference"], n + 1),
                      "partial wait without decision")
                turn = turns[n]
                n += 1
                check(turn["inference"]["request_id"] == f"{name}-{n}", "changed partial decision path")
                offer = hint(catalog, prefix) if name not in ("t0", "t1") else None
                check(turn["hint"] == (identity(offer) if offer else None)
                      and (not turn["adopt"] or offer and turn["role"] != "submit"),
                      "changed partial suggestion")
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
                continue
            cmd, result = record["command"], record["actual"]
            view = observable(result, command=cmd, verbatim=True)
            check("before" in event and record["branch"] == name and record["expected"] is None
                  and event["exit_code"] == result["exit_code"] and event["feedback_id"] == identity(view)
                  and re.fullmatch("[a-f0-9]{64}", view["shell_state_id"] or ""), "changed failed feedback")
            if op is not None:
                check(op["command"] == cmd and op["expected"] == event["feedback_id"] and op["feedback"] == view
                      and op["timeout"] == 900 and op["stdin"] == "", "changed partial operation")
            if kind == "TOOL":
                answer = dict(adopt=True) if pending["adopt"] else dict(role=pending["role"], command=cmd)
                if pending["adopt"]:
                    offer = hint(catalog, prefix)
                    check(offer and name not in ("t0", "t1") and pending["hint"] == identity(offer)
                          and offer["command"] == cmd and pending["role"] == offer["role"],
                          "changed partial adoption")
                check(pending["inference"]["response_sha256"] == identity(answer)
                      and (op is None or op["role"] == pending["role"]), "changed failed tool")
                if op is not None:
                    prefix.append(action_key(op))
                pending = None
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
                    passed[kind] += int(score["passed"])
                elif kind == "ARTIFACT":
                    value = view["stdout"].strip()
                    check(re.fullmatch(r"[a-f0-9]{64}|ABSENT", value), "invalid partial artifact")
                    artifact = int(value != "ABSENT")
            completed[kind] += 1
        check(n == len(turns), "unmatched partial decisions")
        sent, done = issued["TOOL"] - before[0], completed["TOOL"] - before[1]
        parent = path["parent"]
        lineage[name] = lineage[parent] + done
        submit = turns[-1]["inference"] if turns and turns[-1]["role"] == "submit" else {}
        score = outcomes["VERIFY"].get(name, {})
        path_rows.append(dict(graph=label, branch=name, parent=parent, decisions=n, dispatched_tools=sent,
                              completed_tools=done, missing_tool_feedback=sent-done, failed_tools=failed_tools-before[2],
                              hints=sum(t["hint"] is not None for t in turns), adopted=sum(t["adopt"] for t in turns),
                              tools_before_submit=lineage[name] if submit else None,
                              submit_prompt_tokens=submit.get("prompt_tokens"),
                              submit_output_tokens=submit.get("completion_tokens"), artifact_present=artifact,
                              score=score.get("score"), passed=score.get("passed")))
    check(not feedback and raw.get("progress", {}) == outcomes["SCORE"] and raw["scores"] == outcomes["VERIFY"],
          "unmatched failed receipt or score")
    return dict(failed_events_sha256=rollout.digest(event_file), partial_sha256=rollout.digest(trace_file),
                event_rows=len(events), feedback_rows=len(records), observed_paths=len({r["branch"] for r in records}),
                partial_paths=len(paths), decisions=decisions.total(), unapplied_decisions=metered.total()-decisions.total(),
                dispatched_tools=issued["TOOL"], missing_tool_feedback=issued["TOOL"]-completed["TOOL"],
                completed_tools=completed["TOOL"], failed_tools=failed_tools, artifacts=completed["ARTIFACT"],
                scored=completed["SCORE"], passed_scores=passed["SCORE"], verified=completed["VERIFY"],
                passed=passed["VERIFY"]), path_rows


def failed_rows(base, label, completed, groups, *, paths=None):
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
    for i, folder in enumerate(attempts):
        failed = read(folder / "result.json")
        check(folder.name == label + "-" + str(i+1) and failed["status"] == "FAIL"
              and failed["variant"] == "A" and failed["build_id"] == rollout.BUILDS["A"]
              and failed["backend"] == "agentenv-upstream"
              and read(folder / "request.json")["workload"] == workload(task), "wrong failed sample")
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
            totals, details = _failed_trace(folder, label, spec, events, ledger[groups[i]["start"]:end])
            if paths is not None:
                paths.extend(dict(attempt=i+1, **p) for p in details)
            yield dict(**group, **totals)
            continue
        if traced:
            check(not events and not (folder / "partial.json").exists() and not (folder / "failed-events.json").exists(),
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
    if tv:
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


def path_rows(label, source):
    """One row per actual sampling VM. Ancestor counts are shown separately."""
    bounds = dict(budget=sum(source["limits"]["stages"])) if "stages" in source["limits"] else {}
    paths = segments(source)
    catalog = suggestions(paths[:2], source["turns"]) if source["strategy"] == "rollout-tvcache" else {}
    decisions, tools = {None: 0}, {None: 0}
    for path in paths:
        name, parent = path["id"], path["parent"]
        seq = source["turns"][name]
        actions = [o for o in path["ops"] if o["kind"] == "TOOL"]
        prefix = []
        how, origins = Counter(), []
        for turn, op in zip((t for t in seq if t["role"] != "submit"), actions, strict=True):
            if turn["hint"] is not None:
                offered = hint(catalog, prefix)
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
            offered = hint(catalog, prefix)
            check(offered and seq[-1]["hint"] == identity(offered), "unexpected submission hint")
            origins.append("+".join(offered["origins"]))
        yield dict(graph=label, branch=name, parent=parent, **bounds, prior_decisions=decisions[parent],
                   decisions=len(seq), lineage_decisions=decisions[name], tools=len(actions),
                   lineage_tools=tools[name], failed_tools=sum(o["status"] != 0 for o in prefix),
                   roles=" ".join(t["role"] for t in seq),
                   submit_output_tokens=seq[-1]["inference"]["completion_tokens"] if submitted else None,
                   tools_before_submit=tools[name] if submitted else None,
                   artifact_present=int(artifact != "ABSENT") if artifact is not None else None,
                   hint_origins=" ".join(origins), catalog_digest=source.get("catalog_digest"),
                   hints=sum(t["hint"] is not None for t in seq), adopted=how["adopt"],
                   retyped=how["retyped"], changed=how["changed"],
                   prompt_tokens=sum(t["inference"]["prompt_tokens"] for t in seq),
                   completion_tokens=sum(t["inference"]["completion_tokens"] for t in seq),
                   error_reservations=len(source.get("errors", {}).get(name, {}).get("reservations", [])),
                   progress=source.get("progress", {}).get(name, {}).get("score"),
                   decision=path.get("decision"), ending=source["endings"].get(name),
                   checks=len(score["checks"]) if score else None, score=score["score"] if score else None,
                   passed=int(score["passed"]) if score else None, artifact=artifact)


def sample_counts(g, paths):
    return dict(sample_tools=sum(p["tools"] for p in paths), failed_tools=sum(p["failed_tools"] for p in paths),
                terminals=len(g["scores"]), passed=sum(v["passed"] for v in g["scores"].values()))


def counts(g, paths, nodes):
    sums = sample_counts(g, paths)
    sums.update({k: sum(p[k] for p in paths) for k in ("hints", "adopted", "retyped", "changed")})
    sums.update({k: sum(n[k] for n in nodes) for k in ("merged_unhinted", "merged_visible", "merged_fixed")})
    physical = sum(n["tools"] for n in nodes)
    fixed = sum(o["kind"] in ("ARTIFACT", "VERIFY", "SCORE") for p in segments(g) for o in p["ops"])
    check(sums["sample_tools"] == physical + sums["merged_visible"] + sums["merged_unhinted"]
          and fixed == sum(n["fixed"] for n in nodes) + sums["merged_fixed"], "inconsistent operation totals")
    ends = Counter(g["endings"].values())
    saves, forks = sum(n["saved"] for n in nodes), sum(n["parent"] is not None for n in nodes)
    complete = {
        "rollout-bpo": (saves, forks, len(g["endings"])) == (3, 9, 7),
        "rollout-tvcache": len(g["endings"]) == 8,
        "rollout-patr": len(g["waves"]) == 4 and saves == 9 and forks == 12 and ends["prune"] == 3,
    }[g["strategy"]]
    exhaustion = dict(exhausted=ends["budget"]) if "stages" in g["limits"] else {}
    return dict(complete=int(complete and not ends["provider_error"]), replay_tools=physical,
                sample_fixed=fixed, replay_fixed=fixed - sums["merged_fixed"], **sums,
                roots=sum(n["parent"] is None for n in nodes), saves=saves, forks=forks,
                submitted=ends["submitted"], **exhaustion, pruned=ends["prune"],
                provider_errors=ends["provider_error"],
                distinct_artifacts=len({p["artifact"] for p in paths if p["artifact"] not in (None, "ABSENT")}))


def audit(base, label, entries, groups, *, before_freeze=False, codex=False, epcc=False):
    u = base / "upstream"
    folder, ledger = u / "sample" / label, u / "costs" / (label + ".jsonl")
    if before_freeze:
        g, result = upstream_sample(base, label)
    else:
        g, frozen, result = sample(base, label)
        check((base / "frozen" / (label + ".json")).read_bytes() == canonical(frozen) + b"\n",
              "noncanonical export")
    physical_paths(folder, g, result)
    if codex or epcc:
        check(g["origin"] == (flash.ORIGIN if epcc else "codex-cli") and not (folder / "graph.json").exists()
              and all(v["vcpu"] == 2 and v["memory_mib"] == 8192 for v in result["evidence"]["vms"]),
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
    summary = dict(graph=label, digest=frozen["digest"], sample_digest=g["digest"],
                   catalog_digest=g.get("catalog_digest"), sample_failures=len(failures),
                   **counts(g, paths, nodes), elapsed_s=result["elapsed_ns"] / 1e9,
                   result_sha256=rollout.digest(folder / "result.json"), ledger_sha256=rollout.digest(ledger))
    summary.update(costs)
    summary.update(sample_paths=len(paths), replay_paths=len(nodes),
                   branch_points=sum(n["successors"] > 1 for n in nodes),
                   no_fork=int(not any(n["successors"] > 1 for n in nodes)))
    return {k: round(v, 12) if k.endswith("_usd") and v is not None else v
            for k, v in summary.items()}, paths, nodes


def _rejected_usage(base, label, debit):
    """Report what the CLI printed. A rejected decision never refunds its reservation."""
    from evaluation.workloads import codex_provider as cli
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
    from evaluation.workloads import codex_provider as cli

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
        from evaluation.workloads.codex_provider import require_offline
        require_offline()


def tables(base, *, quarantine_overflow=False, before_freeze=False, report_incomplete=False):
    """Keep the full denominator even when the batch stopped without a single graph."""
    upstream = base / "upstream"
    epcc = (base / FLASH_REGISTRATION).exists() or (base / "flash/probe.jsonl").exists()
    codex = not epcc and ((base / CODEX_REGISTRATION).exists() or (base / "cli/probe.jsonl").exists()
                          or any((upstream / "sample").glob("*/trajectory.json")))
    traced = codex or epcc
    expected = registration(codex=codex, flash=epcc)
    allowed = {r["graph"] for r in expected}
    registered = None
    if traced or (base / "registration.json").exists() or (base / "registration-resume.json").exists():
        try:
            if codex and report_incomplete:
                from evaluation.workloads.codex_provider import audit_config
                cfg = audit_config(base)
                expected = [{**r, **cfg} for r in expected]
                check(canonical(read(base / CODEX_REGISTRATION)) == canonical(expected), "changed registration")
            else:
                check_registration(base, codex=codex, flash=epcc)
            registered = identity(expected)
        except INVALID_RECEIPT:
            if not traced or not report_incomplete:
                raise
    sidecars = {t + ".input.json" for t in AGENT_TASKS}
    labels = {p.stem for p in (base / "frozen").glob("*.json") if p.name not in sidecars}
    samples = {p.name for p in (upstream / "sample").glob("*")}
    costs = {p.stem for p in (upstream / "costs").glob("*.jsonl")}
    cli_calls = ({p.parent.name for p in (base / "cli").glob("*/*.json")} - {"probe"}) if codex else set()
    failed = set()
    for attempt in (upstream / "failed").glob("*"):
        name, _, suffix = attempt.name.rpartition("-")
        check(attempt.is_dir() and name in allowed and suffix.isdigit(), "unknown failed attempt")
        failed.add(name)
    check(labels | samples | costs | cli_calls <= allowed, "unknown sample")
    if before_freeze and not report_incomplete:
        check(registered and samples == costs == allowed, "missing registered upstream batch")
    elif not report_incomplete:
        check(labels == samples and costs == labels | failed, "missing sample or receipt")
    # A few pre-existing exports must never cause a report to call portable()
    # on the first available trajectory before all 24 raw sessions pass.
    if traced and labels and not before_freeze:
        _offline(base)
        raw = tables(base, before_freeze=True, report_incomplete=True)
        if not all(r["status"] == "sampled" for r in raw["manifest"]):
            check(report_incomplete, "incomplete upstream batch")
            for r in raw["manifest"]:
                if r["status"] == "sampled":
                    r["status"] = "blocked_batch"
            return raw

    seen, schedule = set(), []
    output = dict(sampling=[], paths=[], prefixes=[], sampled_paths=[], failures=[], failed_paths=[], queue_errors=[], overflow=[],
                  rejected=[], rejected_paths=[], rejected_prefixes=[], probe=[], manifest=[])
    probe_path = base / ("flash/probe.jsonl" if epcc else "cli/probe.jsonl")
    fields = (("provider", "model", "response_model", "thinking", "reasoning_effort", "decision_format") if epcc
              else ("provider", "model", "cli_version", "reasoning_effort"))
    ledger_check = flash_ledger if epcc else partial(_cli_ledger, base)
    probe_ok = False
    if traced and (costs or samples or failed or probe_path.exists()):
        from evaluation.workloads.codex_provider import verify_probe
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
                flash.verify_probe(base)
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
        row.update(registration_digest=registered, sample_digest=None, digest=None, status="missing")
        output["manifest"].append(row)
        if traced:
            row.update({k: entry[k] for k in (*fields, "http_concurrency")})
            if not registered:
                row.update(status="invalid_registration")
                continue
            if not probe_ok and label in costs | samples | failed:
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
                failures = list(failed_rows(base, label, label in samples, groups, paths=interrupted))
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
            summary, paths, nodes = audit(base, label, entries, groups, before_freeze=raw_only, codex=codex, epcc=epcc)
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
    check(len(rows) == 24 and all(r["status"] == "frozen" for r in rows)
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
    check(passed == len(data["manifest"]), f"rollout batch blocked ({passed}/24 verified)")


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
