"""Per-segment evidence for manual screening. Never rank branches or choose cuts."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from evaluation.workloads.common.graphs.rollout_inventory import BPO_SCOPES, approved, check_registration
from evaluation.workloads.common.sampling.collect import verified
from evaluation.workloads.common.sampling.design import evidence
from evaluation.workloads.common.sampling.provenance import physical_paths, read
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.run import read_graph


def simultaneous(events):
    """Wall seconds in autonomous sibling tools, by number of active readers' VMs.

    Time in the same tool window does not imply concurrent reads of the same pages.
    """
    changes = Counter()
    for event in events:
        changes[event["start_ns"]] += 1
        changes[event["end_ns"]] -= 1
    active = last = 0
    totals = Counter()
    for instant, delta in sorted(changes.items()):
        if active:
            totals[active] += instant - last
        active += delta
        last = instant
    return totals


def step(event, command, index, cumulative):
    delta, = evidence([event])
    # A timed-out sampling TOOL can have audited feedback before its timer closes.
    partial = cumulative is None and "end_ns" not in event
    seconds = None if partial else event["elapsed_ns"] / 1e9
    return dict(branch=event["branch_id"], tool=index, cumulative=cumulative, event=delta["event"],
                status=delta["status"], seconds=seconds, start_s=event["start_ns"] / 1e9,
                read_sectors=delta["read"], write_sectors=delta["write"],
                command_sha256=identity(command), feedback_sha256=event["feedback_id"])


def summarize(graph, result):
    check(graph["strategy"] == "rollout-bpo", "BPO only")
    children = {p["id"] for p in graph["waves"][-1]["paths"]}
    check(all(name.startswith("b") for name in children), "missing BPO side branches")
    by_branch = defaultdict(list)
    for event in result["events"]:
        if event["kind"] == "TOOL":
            by_branch[event["branch_id"]].append(event)
    overlap = simultaneous(e for b in children for e in by_branch[b])
    depth = {None: 0}
    paths, steps = [], []
    for wave in graph["waves"]:
        for p in wave["paths"]:
            name, parent = p["id"], p["parent"]
            start = depth[parent]
            tools = [o for o in p["ops"] if o["kind"] == "TOOL"]
            events = by_branch.pop(name, [])
            counts = Counter(op["kind"] for op in p["ops"])
            depth[name] = start + len(tools)
            row = dict(branch=name, parent=parent, inherited=start, tools=len(tools), cumulative=depth[name],
                       wait=counts["WAIT"], artifact=counts["ARTIFACT"], verify=counts["VERIFY"],
                       passed=graph["scores"].get(name, {}).get("passed"), nonzero=0, seconds=0,
                       read_mib=0, write_mib=0)
            for index, (op, event) in enumerate(zip(tools, events, strict=True), 1):
                check(event["feedback_id"] == op["expected"] and event["exit_code"] == op["feedback"]["exit_code"],
                      "different tool event")
                delta = step(event, op["command"], index, start + index)
                row["nonzero"] += int(delta["status"] != 0)
                row["seconds"] += delta["seconds"]
                row["read_mib"] += delta["read_sectors"] / 2048
                row["write_mib"] += delta["write_sectors"] / 2048
                steps.append(delta)
            paths.append(row)
    check(not by_branch, "unmatched tool events")
    return paths, steps, [dict(active=n, seconds=overlap[n]/1e9) for n in range(1, len(children)+1)]


def failed(base, output):
    """Export completed TOOLs from one closed failed attempt, never a replay input."""
    from evaluation.workloads.common.graphs.sampling import tables
    entry, = check_registration(base, flash=True)
    check(entry["scope"] in BPO_SCOPES, "expected single BPO registration")
    audit = tables(base, before_freeze=True, report_incomplete=True)
    row, = audit["manifest"]
    failure, = audit["failures"]
    check(row["status"] == "failed" and failure["attempt"] == 1, "expected a verified failure")
    steps, counts = [], Counter()
    if failure["completed_tools"]:
        folder = base / "upstream/failed" / (entry["graph"] + "-1")
        issued = {d["event"]: d for d in map(json.loads, (folder / "dispatch.jsonl").read_bytes().splitlines())}
        for event in read(folder / "failed-events.json"):
            if event["kind"] == "TOOL" and "feedback_id" in event:
                name = event["branch_id"]
                request = issued[event["event_id"]]
                check(request["kind"] == "TOOL" and request["branch"] == name, "wrong failed dispatch")
                counts[name] += 1
                steps.append(step(event, request["command"], counts[name], None))
    check(len(steps) == failure["completed_tools"], "missing completed tools")
    output.mkdir(mode=0o700)
    for name in ("manifest", "failures", "failed_paths"):
        dump(output / (name + ".csv"), audit[name])
    dump(output / "tools.csv", steps)


def revisions(base, raw):
    """Separate deliberate edits from display variance in actual checkpoint replay."""
    from evaluation.workloads.common.sampling import derived, shared
    if raw.get("scope") not in derived.SCOPES:
        return []
    original = derived.load(base, raw)["ops"]
    first, *trunks, children = raw["waves"]
    natural = shared.canonical_ops(raw, first["paths"][0])
    rebuilt = [o for wave in trunks for o in shared.canonical_ops(raw, wave["paths"][0])]
    rows = []
    if raw["scope"] in derived.PARTIAL:
        check(len(natural) >= len(original) + 2, "missing live submission")
    else:
        check(len(original) == len(natural), "different source path length")
    for i, (new, restored) in enumerate(zip(natural, rebuilt, strict=True), 1):
        source = original[i-1] if i <= len(original) else None
        check(shared.same_step(raw, new, restored), "unverified rebuilt step")
        if source and source["kind"] == "TOOL":
            check(derived.edit(raw["scope"], i, source["command"]) == new["command"], "wrong edit")
        rows.append(dict(step=i, kind=new["kind"], edited=source and source["command"] != new["command"],
                         source_command=source and identity(source["command"]), command=identity(new["command"]),
                         source_status=source and source["status"], status=new["status"],
                         source_feedback=source and source["expected"], current_feedback=new["expected"],
                         rebuilt_feedback=restored["expected"], rules=" ".join(new.get("replay_rules", [])),
                         compared=new.get("replay_expected", new["expected"])))
    return rows


def export(base, output):
    if (base / "upstream/failed").is_dir() and not (base / "audit/manifest.csv").exists():
        return failed(base, output)
    source, = [p for p in approved(base) if p.stem.endswith("-rollout-bpo")]
    folder = base / "upstream/sample" / source.stem
    raw = verified(folder)
    check(raw["digest"] == read_graph(source)["sample_digest"], "different upstream graph")
    result = read(folder / "result.json")
    physical_paths(folder, raw, result)
    paths, tools, overlap = summarize(raw, result)
    changes = revisions(base, raw)
    output.mkdir(mode=0o700)
    for name, rows in (("branches", paths), ("tools", tools), ("overlap", overlap), ("revisions", changes)):
        dump(output / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    export(args.base, args.output)
