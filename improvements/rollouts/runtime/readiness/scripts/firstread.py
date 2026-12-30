"""Collect read hints and timing, and match paired exploration and C4 runs."""
from collections import defaultdict
from importlib import import_module
from statistics import mean

from evaluation.setup.firstread_build import PARENT
from evaluation.workloads.runner import metrics
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import EXPLORE_CAPS

indexed = import_module("improvements.standard-kvm.scripts.indexed_audit")
read = indexed.read
rollout = indexed.rollout
C4 = (indexed.release.RELEASE, indexed.release.FULL)


def advice(folder):
    exits = [v["advice"] for v in rollout.rows(folder / "host-source.jsonl") if v["stage"] == "exit"]
    totals = {}
    for op in ("read", "mmap"):
        for field, unit, scale in (("requests", "requests", 1), ("bytes", "mib", metrics.M),
                                   ("file_bytes", "file_mib", metrics.M), ("ns", "ms", 1e6),
                                   ("failed", "failed", 1), ("file_failed", "file_failed", 1)):
            totals[f"{op}_hint_{unit}"] = sum(x[op][field] for x in exits) / scale
    return totals


def measure(folder, r, name):
    counts, _ = indexed.cut_counters(r)
    details = list(indexed.cuts(r, counts))
    data = indexed.timing(r, name, details)
    keys = ("calls", "saves", "live", "passed", "ends", "cap_hits", "seconds", "start_s", "peak_gib", "gib_s",
            "tool_mean_ms", "tool_p95_ms", "first_p95_ms", "ram_mib", "handoff_ms", "create_ms",
            "installed", "incremental", "discard_acked", "journal_errors", "read_mib", "write_mib")
    tools = [e for e in r["events"] if e["kind"] == "TOOL"]
    children = [e for e in tools if not e["branch_id"].startswith("cut")]
    expected = (6, 4) if name == indexed.release.FULL else (12, 8)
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
