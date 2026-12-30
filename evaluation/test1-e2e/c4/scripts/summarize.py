"""Export cut evidence for a C4 triplet after an independent rollout audit."""
import argparse
from collections import defaultdict
import csv
from hashlib import sha256
import json
from pathlib import Path
import re

from evaluation.workloads.common.graphs.rollout_inventory import check_binding, check_registration
from evaluation.workloads.common.sampling.flash import DESIGNED, FOUR_WAY
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.run import read_trajectory
from evaluation.workloads.tasks.c4.frontier import event_for


def table(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def paired_tools(sent, got):
    """A timeout may be in the feedback log but absent from the partial graph."""
    replies = {r["event"]: r for r in got}
    check(len(replies) == len(got), "duplicate feedback")
    tools = defaultdict(list)
    for d in sent:
        r = replies.pop(d["event"], None)
        check(r and (r["branch"], r["command"]) == (d["branch"], d["command"]), "missing or changed feedback")
        if d["kind"] == "TOOL":
            tools[d["branch"]].append(r["actual"])
    check(not replies, "unexpected feedback")
    return tools


def branches(graph, waves, tools):
    for index, wave in enumerate(waves):
        for path in wave["paths"]:
            name = path["id"]
            steps = tools.pop(name, [])
            turns = graph["turns"][name]
            refs = [t["reuse"] for t in turns if "reuse" in t]
            score = graph["scores"].get(name)
            stages, errors = [], []
            for i, response in enumerate(steps, 1):
                if code := response["exit_code"]:
                    errors.append(f"{code}@{i}")
                evidence = response["c4_frontier"]
                event = event_for(dict(c4_frontier=evidence, status=code)) or evidence["pack"]
                if event != "none":
                    stages.append(f"{event}@{i}")
            yield dict(graph="c4-" + graph["strategy"], wave=index, branch=name, parent=path["parent"],
                       saved=int(bool(path["save"])), decisions=len(turns), reused=len(refs),
                       sources=" ".join(dict.fromkeys(r["source"] for r in refs)),
                       tools=len(steps), nonzero=len(errors), exit_codes=" ".join(errors),
                       timeouts=sum(s["timed_out"] for s in steps), stages=" ".join(stages),
                       ending=graph["endings"].get(name), checks=len(score["checks"]) if score else None,
                       score=score["score"] if score else None, passed=int(score["passed"]) if score else None)
    check(not tools, "unexpected branch")


def observations(folder, label, graph, sent, got, failed):
    """Publish no commands, model text, filesystem names or raw output."""
    from evaluation.workloads.runner.engine import observable
    from evaluation.workloads.common.sampling.design import evidence
    events = (json.loads((folder / "failed-events.json").read_bytes()) if failed else
              json.loads((folder / "result.json").read_bytes())["events"])
    counters = {r["event"]: r for r in evidence(e for e in events if "after" in e)}
    replies = {r["event"]: r["actual"] for r in got}
    indices = defaultdict(int)
    for d in sent:
        if d["kind"] != "TOOL":
            continue
        name = d["branch"]
        indices[name] += 1
        event = d["event"]
        observed = replies[event]
        delta = counters.pop(event)
        check(delta["branch"] == name and delta["status"] == observed["exit_code"], "unpaired tool event")
        view = observable(observed, command=d["command"], verbatim=True)
        shard = view["c4_frontier"].get("observed") or {}
        turn = graph["turns"][name][indices[name]-1]
        yield dict(graph=label, branch=name, tool=indices[name], event=event, role=turn["role"],
                   status=delta["status"], timed_out=int(view["timed_out"]),
                   read_sectors=delta["read"], write_sectors=delta["write"],
                   generation=shard.get("generation"), files=shard.get("files"), shard_bytes=shard.get("bytes"),
                   source=turn.get("reuse", {}).get("source"), source_index=turn.get("reuse", {}).get("index"),
                   command_sha256=identity(d["command"]), feedback_sha256=identity(view))
    check(not counters, "extra device observations")


def add_system(output, system, graphs, prefixes):
    """Keep the denominator and only the verified cells from the offline suite."""
    status = table(system / "status.csv")
    check([(r["graph"], r["digest"]) for r in status] == [(r["graph"], r["digest"]) for r in graphs]
          and all(r["diagnostics"] == "excluded" and r["solo_paths"] == "0"
                  and r["timing"] in ("pending", "incomplete", "verified") for r in status),
          "different graph inventory or replay protocol")
    dump(output / "status.csv", status)
    done = {r["graph"]: r["digest"] for r in status if r["timing"] == "verified"}
    saved = {g: sum(int(p["saved"]) for p in prefixes if p["graph"] == g) for g in done}
    for name in ("cost", "saves", "effects"):
        path = system / (name + ".csv")
        if not done or name == "saves" and not any(saved.values()):
            check(not path.exists(), "unexpected system rows")
            continue
        rows = table(path)
        arm, order = ("baseline", "SD") if name == "effects" else ("variant", "SDI")
        check(all(r["graph"] in done and r["round"] == "r1" and r.get("solo", "0") == "0"
                  and (name == "saves" or r["digest"] == done[r["graph"]]) for r in rows)
              and [(r["graph"], r[arm]) for r in rows] ==
              [(g, a) for g in done for a in order for _ in range(saved[g] if name == "saves" else 1)],
              "different system graph, order or count")
        dump(output / (name + ".csv"), rows)


def bpo_windows(system, row):
    """Locate the group high-water mark and the overlap of the leaves' first tools."""
    from evaluation.workloads.runner.metrics import blocks
    from evaluation.workloads.runner.waves import memory_bins, memory_window
    label, variant = row["graph"], row["variant"]
    folder = system.parent / f"{label}-r1-{variant}" / "replay" / label / ("C" if variant == "I" else "S")
    raw = folder / "result.json"
    check(digest(raw) == row["result_sha256"], "different timed result")
    result = json.loads(raw.read_bytes())
    series = list(map(json.loads, (folder / "monitor/host-timeseries.jsonl").read_bytes().splitlines()))
    window = memory_window(result, series)
    check(round(window["peak_gib"], 6) == float(row["peak_gib"]), "different group peak")
    events = [e for e in result["events"] if e["branch_id"].startswith("b")]
    first = [e for e in events if e["kind"] == "TOOL" and e["index"] == 0]
    end = max((e["end_ns"] for e in events if e["kind"] == "TOOL"), default=None)
    out = dict(graph=label, variant=variant, digest=row["digest"], result_sha256=row["result_sha256"],
               peak_lo_ms=window["peak_lo_ms"], peak_hi_ms=window["peak_hi_ms"],
               last_tool_ms=end / 1e6 if end else None,
               first_tools=" ".join(sorted(e["branch_id"] for e in first)),
               first_root_read_mib=sum(blocks(e, "read") for e in first) / 2**20)
    if not window["peak_ambiguous"]:
        lo, hi = window["peak_lo_ms"] * 1e6, window["peak_hi_ms"] * 1e6
        for kind in ("TOOL", "VERIFY"):
            out["peak_" + kind.lower()] = " ".join(sorted(
                e["branch_id"] for e in events if e["kind"] == kind and e["start_ns"] <= lo and hi <= e["end_ns"]))
    if len(first) >= 2:
        start = max(e["start_ns"] for e in first)
        end = min(e["end_ns"] for e in first)
        if start < end:
            part = memory_bins(series, result["rollout_start_monotonic_ns"], [start, end])[1]
            check(part["covered_ns"] == end - start, "missing first-tool overlap")
            out.update(overlap_start_ms=start / 1e6, overlap_end_ms=end / 1e6,
                       overlap_s=(end-start) / 1e9, overlap_avg_gib=part["gib_s"] * 1e9 / (end-start))
    return out


def first_difference(base, system, row):
    """Reconcile an interrupted full-graph run without accepting a changed response."""
    from evaluation.workloads.common.replay.replay import comparison
    from evaluation.workloads.runner.engine import observable
    from evaluation.workloads.runner.run import read_graph
    label = row["graph"]
    record, = system.parent.glob(f"{label}-r1-*/replay/{label}/*/first-divergence.json")
    folder = record.parent
    result = json.loads((folder / "result.json").read_bytes())
    graph = read_graph(system.parent / "frozen" / (label + ".json"))
    first = json.loads(record.read_bytes())
    check(result["status"] == "FAIL" and result["service_cleanup"]["verified"] and
          first["graph"] == graph["digest"] == row["digest"], "unverified failure")
    events = json.loads((folder / "failed-events.json").read_bytes())
    started = {e["event_id"]: e for e in events if e["kind"] == "TOOL"}
    replies = [json.loads(line) for line in (folder / "feedback.jsonl").read_bytes().splitlines()]
    replies = {r["event"]: r for r in replies if r["event"] in started}
    unresolved = started.keys() - replies.keys()
    check(first["kind"] == "TOOL" and first["event"] in replies, "expected a TOOL comparison")
    source = base / "upstream/sample" / label / "feedback.jsonl"
    branch, index = first["branch"], first["operation"] - 1
    a = [r for r in map(json.loads, source.read_bytes().splitlines()) if r["branch"] == branch][index]
    b = replies[first["event"]]
    path, = [p for w in graph["waves"] for p in w["paths"] if p["id"] == branch]
    op = path["ops"][index]
    check(a["command"] == b["command"] == op["command"] and b["branch"] == branch,
          "changed command or branch")
    views = []
    for kind, r in (("expected", a), ("actual", b)):
        raw = observable(r["actual"], command=r["command"], verbatim=True)
        view, rules = comparison(graph, raw)
        check(identity(raw) == first["raw_" + kind] and identity(view) == first[kind]
              and view["exit_code"] == first[kind + "_status"] and rules == first["rules"],
              "changed divergence evidence")
        views.append(view)
    before, after = views
    check(before != after and op["expected"] == first["raw_expected"]
          and op.get("replay_expected", op["expected"]) == first["expected"], "different source feedback")
    data = dict(graph=label, variant=folder.parents[2].name.split("-")[-1], digest=graph["digest"],
                branch=branch, tool=index + 1, sample_event=a["event"], event=b["event"],
                started=len(started), replies=len(replies), unresolved=" ".join(sorted(unresolved)),
                fields=" ".join(sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))),
                rules=" ".join(first["rules"]), expected=first["expected"], actual=first["actual"],
                expected_status=first["expected_status"], actual_status=first["actual_status"],
                record_sha256=digest(record), result_sha256=digest(folder / "result.json"),
                events_sha256=digest(folder / "failed-events.json"), feedback_sha256=digest(folder / "feedback.jsonl"))
    # Attribute a single changed df line only if the rest of both streams matches exactly.
    space = re.compile(r"(?m)^(/dev/\S+ +\d+ +)(\d+)( +)(\d+)( +\d+% +/)$")
    if data["fields"] == "stdout" and "df -B1" in a["command"]:
        m, n = [space.search(v["stdout"]) for v in views]
        if m and n and space.sub(r"\1\3\5", before["stdout"], count=1) == space.sub(
                r"\1\3\5", after["stdout"], count=1):
            data.update(used_a=m[2], used_replay=n[2], available_a=m[4], available_replay=n[4])
    return data


def summarize(report, output, system=None):
    base = report.parent
    expected = check_registration(base, flash=True)
    check(len(expected) == 3 and all(e.get("scope") == "c4" and e.get("schedule") in FOUR_WAY
                                     for e in expected), "expected a shared C4 pilot")
    graphs, paths, tools, reviews = [], [], [], []
    for entry, row in zip(expected, table(report / "manifest.csv"), strict=True):
        label = entry["graph"]
        check(row["graph"] == label and row["registration_digest"] == identity(expected),
              "different registration or order")
        counts = {k: row[k] for k in ("graph", "status", "sample_digest", "provider_attempts", "provider_receipts",
                                      "provider_unknown", "max_inflight", "verified_tokens", "reviewed",
                                      "estimated_usd", "ledger_sha256")}
        graphs.append(counts)
        if row["status"] == "missing":
            continue
        upstream = base / "upstream"
        check(digest(upstream / "costs" / (label + ".jsonl")) == row["ledger_sha256"], "changed ledger")
        if row["status"] == "failed":
            failed, = [r for r in table(report / "failures.csv") if r["graph"] == label]
            folder = upstream / "failed" / (label + "-" + failed["attempt"])
            raw = folder / "partial.json"
            check(digest(raw) == failed["partial_sha256"] and digest(folder / "result.json") == failed["result_sha256"]
                  and digest(folder / "feedback.jsonl") == failed["feedback_sha256"], "changed failed receipt")
            counts["partial_sha256"] = failed["partial_sha256"]
            partial = json.loads(raw.read_bytes())
            graph, last = partial["graph"], partial["unfinished_wave"]
            waves = graph["waves"] + ([last] if last else [])
            audit_rows = table(report / "failed_paths.csv")
        else:
            check(row["status"] in ("missing_frozen", "frozen"), "expected an audited upstream sample")
            folder = upstream / "sample" / label
            graph = read_trajectory(folder / "trajectory.json")
            check(graph["digest"] == row["sample_digest"], "changed trajectory")
            waves = graph["waves"]
            if row["status"] == "frozen":
                from evaluation.workloads.runner.run import read_graph
                frozen = read_graph(base / "frozen" / (label + ".json"))
                check(frozen["digest"] == row["digest"] and digest(folder / "result.json") == row["result_sha256"],
                      "different frozen graph or result")
                counts["digest"] = row["digest"]
                audit_rows = table(report / "paths.csv")
            else:
                audit_rows = table(report / "sampled_paths.csv")
        check_binding(graph, expected)
        check(graph["strategy"] == entry["strategy"], "wrong strategy")
        sent = [json.loads(line) for line in (folder / "dispatch.jsonl").read_bytes().splitlines()]
        got = [json.loads(line) for line in (folder / "feedback.jsonl").read_bytes().splitlines()]
        rows = list(branches(graph, waves, paired_tools(sent, got)))
        if entry["schedule"] == DESIGNED:
            tools.extend(observations(folder, label, graph, sent, got, row["status"] == "failed"))
            for key, decision in sorted(graph["design"].items()):
                reviews.append(dict(graph=label, review=key, context_sha256=decision["review"],
                                    decision_sha256=identity(decision), cuts=" ".join(map(str, decision.get("cuts", []))),
                                    until=decision.get("until"), winner=decision.get("winner"),
                                    source=decision.get("source"), depth=decision.get("depth"),
                                    sources=" ".join(decision.get("sources", []))))
        actual = [(p["branch"], p["tools"], p["nonzero"], p["decisions"], p["reused"]) for p in rows]
        audited = [(p["branch"], int(p.get("completed_tools", p.get("tools"))), int(p["failed_tools"]),
                    int(p["decisions"]), int(p["reused"])) for p in audit_rows if p["graph"] == label]
        check(actual == audited, "branch counts differ from audit")
        paths.extend(rows)
        counts.update(dispatched=len(sent), feedback=len(got), result_sha256=digest(folder / "result.json"))
    output.mkdir(mode=0o700)
    dump(output / "sampling.csv", graphs)
    dump(output / "paths.csv", paths)
    dump(output / "tools.csv", tools)
    dump(output / "decisions.csv", reviews)
    if expected[0]["schedule"] == DESIGNED and all(r["status"] == "frozen" for r in graphs):
        prefixes = table(report / "prefixes.csv")
        check({r["graph"]: r["digest"] for r in prefixes} == {r["graph"]: r["digest"] for r in graphs},
              "different frozen prefixes")
        dump(output / "prefixes.csv", prefixes)
        if system:
            add_system(output, system, graphs, prefixes)
            interrupted = [r for r in table(system / "status.csv") if r["timing"] == "incomplete"]
            dump(output / "divergence.csv", [first_difference(base, system, r) for r in interrupted])
            if (output / "cost.csv").exists():
                dump(output / "bpo_windows.csv", [bpo_windows(system, r) for r in table(output / "cost.csv")
                                                  if r["graph"] == "c4-rollout-bpo"])
    else:
        check(system is None, "system results require a frozen designed batch")
    with (output / "SHA256SUMS").open("x") as f:
        for path in sorted(output.glob("*.csv")):
            print(f"{digest(path)}  {path.name}", file=f)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--system", type=Path, help="matching e2e report directory")
    args = parser.parse_args()
    summarize(args.report.resolve(strict=True), args.output, args.system)
