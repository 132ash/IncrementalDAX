"""Recheck A captures, paired natural-cache replays and isolated C4 probes."""
import argparse
from collections import defaultdict
from importlib import import_module
from pathlib import Path
from statistics import mean

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.setup.firstread_build import PARENT
from evaluation.workloads.portable import portable
from evaluation.workloads.runner.engine import graph_id, identity, observable
from evaluation.workloads.runner import metrics
from evaluation.workloads.runner.backends import BULK_BUILD, FIRSTREAD_BUILD, INDEXED_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import EXPLORE_CAPS, graph_path
from evaluation.workloads.runner.run import read_graph

indexed = import_module("improvements.indexed-handoff.scripts.audit")
read = indexed.read
rollout = indexed.rollout
C4 = (indexed.reuse.RELEASE, indexed.reuse.FULL)
EARLY = {
    "tokens-explore-bpo": "24d60e1d11dbba41d3042e2c59ff4d869663f2ec1fd342faaf9bfedf1be03895",
    "tokens-explore-tvcache": "348a676a1c8aa7a90ca7938ad3fe233395f4606feefb4183b21aba92373eff57",
    "tokens-explore-patr": "56736c079b4ce264e0b48f0e094c6ed1ff92d6d0ac513e9e5885d4da16695426",
}


def capture(folder, graph):
    r = read(folder / "result.json")
    indexed.reuse.clean(r)
    source = read_graph(folder / "graph.json")
    check(r["variant"] == "A" and r["graph_id"] == source["digest"] and portable(source) == graph,
          "frozen graph differs from original recording")
    metrics.verify_events(graph, r)
    return dict(graph=folder.name, digest=graph["digest"], recording=source["digest"],
                seconds=r["elapsed_ns"] / 1e9, result_sha256=rollout.digest(folder / "result.json"))


def advice(folder):
    exits = [v["advice"] for v in rollout.rows(folder / "host-source.jsonl") if v["stage"] == "exit"]
    totals = {}
    for op in ("read", "mmap"):
        for field, unit, scale in (("requests", "requests", 1), ("bytes", "mib", metrics.M),
                                   ("file_bytes", "file_mib", metrics.M), ("ns", "ms", 1e6),
                                   ("failed", "failed", 1), ("file_failed", "file_failed", 1)):
            totals[f"{op}_hint_{unit}"] = sum(x[op][field] for x in exits) / scale
    return totals


def failed_meter(folder, r, graph):
    """Keep the original failure. Verify the exact scope of the extra progress line."""
    row = rollout.rows(folder / "feedback.jsonl")[-1]
    op = graph["waves"][2]["paths"][0]["ops"][0]
    raw = row["actual"]
    check(r["status"] == "FAIL" and r["failure_phase"] == "rollout"
          and folder.parts[-4:] == ("startup", "replay", "retail-explore-bpo", "C")
          and row["branch"] == "cut2" and row["command"] == op["command"]
          and identity(observable(raw)) != op["expected"]
          and identity(observable(raw, command=row["command"])) == op["expected"],
          "unexpected failure")
    rollout.clean(r["service_cleanup"])
    check(r["service_cleanup"]["verified"], "cleanup failed")
    return dict(batch="startup", graph=folder.parent.name, arm="I", branch=row["branch"],
                reason="DuckDB progress line", result_sha256=rollout.digest(folder / "result.json"))


def measure(folder, r, name):
    counts, _ = indexed.cut_counters(r)
    details = list(indexed.cuts(r, counts))
    data = indexed.timing(r, name, details)
    keys = ("calls", "saves", "live", "passed", "ends", "cap_hits", "seconds", "start_s", "peak_gib", "gib_s",
            "tool_mean_ms", "tool_p95_ms", "first_p95_ms", "ram_mib", "handoff_ms", "create_ms",
            "installed", "incremental", "discard_acked", "journal_errors", "read_mib", "write_mib")
    tools = [e for e in r["events"] if e["kind"] == "TOOL"]
    children = [e for e in tools if not e["branch_id"].startswith("cut")]
    expected = (6, 4) if name == indexed.reuse.FULL else (12, 8)
    check((len(tools), len(children)) == expected and data["passed"] == data["ends"] > 0,
          "wrong tool or branch count")
    stats = {k: data[k] for k in keys}
    stats.update(child_ms=mean(e["elapsed_ns"] for e in children) / 1e6,
                 child_p95_ms=metrics.percentile([e["elapsed_ns"] for e in children], .95) / 1e6,
                 prefix_tool_s=sum(e["elapsed_ns"] for e in tools if e["branch_id"].startswith("cut")) / 1e9,
                 read_ios=r["io_delta"]["rios"],
                 avg_gib=data["gib_s"] / data["seconds"])
    return stats | advice(folder)


def compare(rows, labels=EXPLORE_CAPS):
    pairs = defaultdict(dict)
    for row in rows:
        if row["graph"] in EXPLORE_CAPS:
            pair = pairs[row["graph"]]
            check(row["arm"] in ("S", "I") and row["arm"] not in pair, "duplicate or unexpected arm")
            pair[row["arm"]] = row
    check(pairs.keys() == set(labels), "expected all exploration graphs")
    for name in labels:
        pair = pairs[name]
        check(pair.keys() == {"S", "I"}, "missing arm")
        s, i = pair["S"], pair["I"]
        check(all(s[k] == i[k] for k in ("digest", "build", "calls", "saves", "live", "passed", "ends")),
              "different work")
        out = dict(graph=name, first="S" if s["ordinal"] < i["ordinal"] else "I")
        for k in ("seconds", "peak_gib", "avg_gib", "gib_s", "child_ms", "tool_mean_ms", "start_s"):
            out["S_" + k], out["I_" + k] = s[k], i[k]
            out["reduction_pct_" + k] = 100 * (1 - i[k] / s[k])
        yield out


def controls(rows):
    """Match the two C4 inputs separately. Preserve both orders, even on a reversal."""
    probes = {(r["batch"], r["graph"]): r for r in rows if r["graph"] in C4}
    check(len(probes) == sum(r["graph"] in C4 for r in rows) == 8, "missing or duplicate control")
    for n, (old, new) in enumerate((("parent", "cost"), ("reverse", "repeat")), 1):
        for label in C4:
            a, b = probes[old, label], probes[new, label]
            check(a["digest"] == b["digest"] and a["arm"] == b["arm"] == "I"
                  and a["build"] == PARENT != b["build"]
                  and (a["ordinal"] < b["ordinal"]) == (n == 2), "unmatched C4 inputs or order")
            pair = dict(pair=n, graph=label, first=new if n == 1 else old)
            for key in ("child_ms", "seconds", "incremental"):
                pair["old_" + key], pair["new_" + key] = a[key], b[key]
            pair["child_reduction_pct"] = 100 * (1 - b["child_ms"] / a["child_ms"])
            yield pair


def tables(base, *, partial=False):
    manifest = read(base / "manifest.json")
    flags = manifest["standard_kvm"]
    check(manifest["build_id"] == build_identity(manifest) and flags["build"] == FIRSTREAD_BUILD
          and flags["firstread"] is True and flags["indexed"] is True, "expected firstread build")
    manifests = {manifest["build_id"]: manifest}
    if (base / "indexed.json").exists():
        parent = read(base / "indexed.json")
        check(parent["standard_kvm"]["build"] == INDEXED_BUILD and
              parent["build_id"] == build_identity(parent) == PARENT, "expected indexed control")
        manifests[PARENT] = parent
    if (base / "bulk.json").exists():
        bulk = read(base / "bulk.json")
        check(bulk["standard_kvm"] == dict(flags, build=BULK_BUILD, bulk=True) and
              bulk["build_id"] == build_identity(bulk) and
              manifest["optimization_inputs"].items() <= bulk["optimization_inputs"].items(),
              "unexpected read-only derivative")
        manifests[bulk["build_id"]] = bulk
    output, timed, seen, graphs = defaultdict(list), [], set(), {}
    for name in EXPLORE_CAPS:
        path = base / ("sftgraphs" if name in EARLY else "frozen") / (name + ".json")
        if partial and not path.is_file():
            continue
        graph = graphs[name] = read_graph(path)
        if not partial:
            check(graph == read_graph(graph_path(name)), "capture differs from published graph")
        src = "sftrecord" if name in EARLY else "record"
        output["captures"].append(capture(base / src / "record" / name, graph))
    for file in sorted(base.glob("*/replay/*/[SC]/result.json")):
        folder = file.parent
        sub, name = folder.parents[2].name, folder.parent.name
        r = read(file)
        check(r["run_id"] not in seen, "duplicate receipt")
        seen.add(r["run_id"])
        check(name in EXPLORE_CAPS or name in C4, "unknown graph")
        if name in EARLY and sub == "cost":
            # The superseded task used the same image and a different set of
            # commands. Pin the exact frozen command + feedback digest.
            graph = read(base / "frozen" / (name + ".json"))
            check(graph["digest"] == graph_id(graph) == EARLY[name], "changed pilot graph")
        else:
            graph = graphs[name] if name in EXPLORE_CAPS else indexed.graph_for(base, name)
        if r["status"] != "PASS":
            output["failures"].append(failed_meter(folder, r, graph))
            continue
        arm = indexed.arm_name(folder.name, r["switches"])
        check(arm in ("S", "I") and (name in C4 or r["build_id"] == manifest["build_id"]), "wrong arm")
        indexed.validate(folder, r, graph, manifests[r["build_id"]], profile=(1, 4096, 12))
        identity = dict(batch=sub, graph=name, arm=arm, digest=graph["digest"],
                        build=r["build_id"], result_sha256=rollout.digest(file))
        if sub == "bulk":
            check(name in C4 and arm == "I" and r["build_id"] == bulk["build_id"], "wrong bulk arm")
            output["bulk"].append(identity | measure(folder, r, name))
        elif indexed.is_proof(sub, name, r):
            output["proof"].append(identity | indexed.proof(r, arm))
        else:
            timed.append((r["rollout_start_monotonic_ns"], identity | measure(folder, r, name)))
    output["runs"] = [dict(ordinal=n, **row) for n, (_, row) in enumerate(sorted(timed), 1)]
    if not partial:
        check(len(output["bulk"]) == 2 and {r["graph"] for r in output["bulk"]} == set(C4)
              and len(output["failures"]) == 1, "incomplete derivative or failed probe")
        check(len(output["proof"]) == 1 and output["proof"][0]["arm"] == "I" and
              output["proof"][0]["build"] == manifest["build_id"], "missing independent reread")
        output["controls"] = list(controls(output["runs"]))
        main, repeats, pilot, duration = [], [], [], []
        for row in output["runs"]:
            if row["graph"] not in EXPLORE_CAPS:
                continue
            if row["graph"] in EARLY and row["batch"] == "cost":
                pilot.append(row)
            elif row["batch"] == "duration":
                check(row["arm"] == "S", "invalid duration reference")
                duration.append(row["graph"])
            elif row["batch"] in ("cost", "sftpair"):
                main.append(row)
            else:
                repeats.append(row)
        check(duration == ["c4-explore-patr", "maven-explore-patr"], "missing duration reference")
        output["pilot"] = list(compare(pilot, EARLY))
        output["pairs"] = list(compare(main))
        labels = sorted({r["graph"] for r in main if r["start_s"] > 3 or r["seconds"] > 30})
        output["rechecks"] = list(compare(repeats, labels))
        order = {r["graph"]: r["first"] for r in output["pairs"]}
        check(all(r["first"] != order[r["graph"]] for r in output["rechecks"]), "wrong recheck order")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--partial", action="store_true")
    args = parser.parse_args()
    data = tables(args.batch, partial=args.partial)
    args.out.mkdir(parents=True, exist_ok=False)
    for key, rows in data.items():
        metrics.dump(args.out / (key + ".csv"), rows)
