"""Recompute the complete 6 x 3 paired matrix from private receipts."""
import argparse
from collections import Counter
from math import isfinite
from pathlib import Path
from statistics import geometric_mean, median

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.runner.backends import READAHEAD_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import EXPLORE_CAPS, EXPLORE_STRATEGIES, EXPLORE_TASKS
from improvements.tail.scripts.audit import backing, phases, read, rollout
from .run import CPUS, CROSSED, RECHECKS, ROUNDS, intervals, quiet, schedule

METRICS = ("peak_gib", "avg_gib", "gib_s", "tool_mean_ms", "tool_p95_ms", "child_ms",
           "child_p95_ms", "first_p95_ms", "seconds", "start_s", "prefix_tool_s", "create_ms")


def compare(rows, graphs=EXPLORE_CAPS, rounds=ROUNDS):
    table = {(v["round"], v["graph"], v["arm"]): v for v in rows}
    check(len(table) == len(rows) and set(table) == {
        (n, g, a) for n in rounds for g in graphs for a in "SI"}, "incomplete or duplicated pair")
    pairs, summary = [], []
    for graph in graphs:
        group = []
        for rnd in rounds:
            s, i = (table[rnd, graph, arm] for arm in "SI")
            check(all(s[k] == i[k] for k in ("digest", "build", "calls", "saves", "live", "ends", "passed"))
                  and abs(s["position"] - i["position"]) == 1, "unpaired runs")
            pair = dict(round=rnd, graph=graph, first="S" if s["position"] < i["position"] else "I")
            for k in METRICS:
                check(all(isfinite(v[k]) and v[k] > 0 for v in (s, i)), f"invalid {k}")
                pair[k + "_pct"] = 100 * (i[k] / s[k] - 1)
            pair.update(peak_saved_mib=1024*(s["peak_gib"] - i["peak_gib"]),
                        start_delta_s=i["start_s"] - s["start_s"],
                        prefix_delta_s=i["prefix_tool_s"] - s["prefix_tool_s"],
                        seconds_delta=i["seconds"] - s["seconds"])
            group.append(pair)
        check(group[0]["first"] != group[1]["first"], "same order in both rounds")
        pairs.extend(group)
        out = dict(graph=graph, min_peak_saved_pct=min(-v["peak_gib_pct"] for v in group),
                   peak_spread_pp=abs(group[0]["peak_gib_pct"] - group[1]["peak_gib_pct"]))
        for k in METRICS:
            field = k + "_pct"
            out[field] = median(p[field] for p in group)
            for p in group:
                out[p["round"] + "_" + field] = p[field]
        summary.append(out)
    return pairs, summary


def aggregates(pairs, tasks=EXPLORE_TASKS, strategies=EXPLORE_STRATEGIES):
    for label in ("all", *strategies, *tasks):
        for rnd in ("both", *ROUNDS):
            part = [p for p in pairs if (rnd == "both" or p["round"] == rnd)
                    and (label == "all" or label in p["graph"].split("-", 1))]
            row = dict(group=label, round=rnd, pairs=len(part))
            for k in METRICS:
                values = [p[k + "_pct"] for p in part]
                row[k + "_pct"] = 100 * (geometric_mean(1 + n/100 for n in values) - 1)
                row[k + "_lower"] = sum(n < 0 for n in values)
            for metric, key in (("seconds", "wall"), ("tool_mean_ms", "tools"), ("child_ms", "child")):
                row[key + "_over_5"] = sum(1 + p[metric + "_pct"]/100 > 1.05 for p in part)
            yield row


def flagged(rows):
    """Diagnostic selection after the primary comparison. Never exclude a slow sample."""
    _, summary = compare(rows)
    for row in summary:
        g = row["graph"]
        reasons = []
        if any(v["graph"] == g and v["start_s"] > 3 for v in rows):
            reasons.append("start")
        if row["min_peak_saved_pct"] < 10 or row["peak_spread_pp"] > 5:
            reasons.append("peak")
        for k in ("seconds", "tool_mean_ms", "child_ms"):
            ratios = [1 + row[r + "_" + k + "_pct"]/100 for r in ROUNDS]
            if min(ratios) > 1.05 or max(ratios) > 1.10:
                reasons.append(k)
        if reasons:
            yield dict(graph=g, triggers=" ".join(reasons))


def recheck_order(labels, rnd):
    check(rnd in RECHECKS + CROSSED, "unknown verification batch")
    arms = "CS" if rnd in CROSSED else "SC"
    order = [(v["graph"], a) for v in labels for a in arms]
    return order if rnd in (RECHECKS[0], CROSSED[0]) else order[::-1]


def validate_ready(batch, manifest, order, quiet_intervals=None):
    ready = read(batch / "ready.json")
    check(ready["order"] == [list(x) for x in order]
          and ready["cpus"] == CPUS and ready["node"] == 0
          and ready["build"] == manifest["build_id"], "settings differ")
    samples = ready["samples"]
    n = quiet_intervals or intervals(batch.name)
    check(len(samples) > n and all(b["ns"] - a["ns"] >= 1_000_000_000 and quiet(a, b)
                                  for a, b in zip(samples[-n-1:], samples[-n:])),
          "missing quiet interval")
    return ready


def tables(base, recheck=False, cross=False, *, caps=EXPLORE_CAPS, tasks=EXPLORE_TASKS,
           strategies=EXPLORE_STRATEGIES, order_for=schedule, quiet_intervals=None,
           phase_rows=phases, expected_build=READAHEAD_BUILD):
    from .measure import audit_run
    manifest = read(base / "manifest.json")
    flags = manifest["standard_kvm"]
    check(manifest["build_id"] == build_identity(manifest) and flags["build"] == expected_build
          and flags["firstread"] and flags["base"], "wrong installation")
    seed = read(base / "seed/target.json")
    runs, confirmations, host, stages = [], [], [], []
    prepared, previous, payloads = None, 0, {}
    check(not (recheck or cross) or caps == EXPLORE_CAPS, "rechecks belong to original matrix")
    extra_rounds = (RECHECKS if recheck or cross else ()) + (CROSSED if cross else ())
    for rnd in ROUNDS + extra_rounds:
        batch = base / rnd
        order = order_for(rnd) if rnd in ROUNDS else recheck_order(flagged(runs), rnd)
        ready = validate_ready(batch, manifest, order, quiet_intervals)
        check(read(batch / "target.json") == dict(seed, repeat_of=str(base / "seed"),
                                                  runtime_root=str(batch / "runtime")), "batch drift")
        if prepared is None:
            prepared = ready["prepared"]
        check(prepared == ready["prepared"], "seed changed")
        for j, (a, b) in enumerate(zip(ready["samples"], ready["samples"][1:]), 1):
            elapsed = (b["ns"] - a["ns"]) / 1e9
            host.append(dict(round=rnd, interval=j, seconds=elapsed, quiet=int(quiet(a, b)),
                             queued=b["queued"], mib_s=(b["sectors"] - a["sectors"])/2048/elapsed,
                             **{k + "_pct": (b[k] - a[k])/1e4/elapsed for k in ("cpu", "io", "memory")}))
        check(ready["samples"][0]["ns"] > previous, "overlapping rounds")
        previous = ready["samples"][-1]["ns"]
        check({(p.parent.parent.name, p.parent.name) for p in (batch / "replay").glob("*/*/result.json")}
              == set(order), "unexpected or missing receipts")
        for position, (graph, arm) in enumerate(order, 1):
            folder = batch / "replay" / graph / arm
            result = read(folder / "result.json")
            start = result["rollout_start_monotonic_ns"]
            check(start > previous, "out-of-order or overlapping executions")
            previous = start + result["elapsed_ns"]
            row = audit_run(folder, manifest, caps, expected_build=expected_build)
            key = graph.split("-", 1)[0], arm
            original = backing(folder)
            check(original == payloads.setdefault(key, original), "different prepared files")
            image = result["image"]["reference"].split("@")[-1]
            matches = [v for v in prepared if v["arm"] == arm and v["key"] == original[0]
                       and v["image"] == image]
            check(len(matches) == 1, "cache key drift")
            tags = dict(round=rnd, position=position, graph=graph, arm="S" if arm == "S" else "I")
            dest = runs if rnd in ROUNDS else confirmations
            dest.append(tags | row)
            stages.extend(phase_rows(folder, result, rollout.rows(folder / "monitor/host-timeseries.jsonl"), tags))
    check(len(set(r["result_sha256"] for r in runs + confirmations)) == len(runs) + len(confirmations)
          and len(payloads) == len(prepared) == 2 * len(tasks), "duplicate or unaccounted inputs")
    images = []
    for (task, arm), (key, _, _) in payloads.items():
        info, = (v for v in prepared if v["key"] == key and v["arm"] == arm)
        images.append(dict(task=task, arm="S" if arm == "S" else "I", image=info["image"],
                           prepare_s=info["elapsed_ns"]/1e9, logical_gib=info["size"]/2**30))
    check(Counter(x["task"] for x in images) == Counter({t: 2 for t in tasks}), "missing image")
    pairs, summary = compare(runs, caps)
    labels = list(flagged(runs)) if caps == EXPLORE_CAPS else []
    data = dict(runs=runs, pairs=pairs, summary=summary, aggregate=list(aggregates(pairs, tasks, strategies)),
                host=host, preparation=images, phases=stages, flagged=labels)
    if extra_rounds:
        data.update(rechecks=confirmations, recheck_pairs=[])
        for rounds in (RECHECKS, CROSSED) if cross else (RECHECKS,):
            subset = [v for v in confirmations if v["round"] in rounds]
            extra, _ = compare(subset, [v["graph"] for v in labels], rounds)
            data["recheck_pairs"].extend(extra)
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--recheck", action="store_true")
    parser.add_argument("--cross", action="store_true", help="also audit matched-position checks")
    args = parser.parse_args()
    data = tables(args.base.resolve(strict=True), args.recheck, args.cross)
    args.output.mkdir(mode=0o700, exist_ok=False)
    for name, rows in data.items():
        path = args.output / (name + ".csv")
        if name == "flagged" and not rows:
            path.write_text("graph,triggers\n")
        else:
            dump(path, rows)
