"""Attribute long publication windows in GPT PaTR replays without probing the VMs."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import BRANCH_GPT_DIR, EXPLORE_TASKS
from improvements.rollouts.controlled.branching.scripts.matrix import ROUNDS


def overlap(publications, samples, origin):
    """Sample wholly inside the intersection, excluding adjacent solve and restore work."""
    start = origin + max(e["start_ns"] for e in publications)
    end = origin + min(e["end_ns"] for e in publications)
    window = [s for s in samples if start <= s["monotonic_ns"] <= end]
    row = dict(overlap_ms=max(0, end-start)/1e6, samples=len(window),
               covered_ms=None, io_full_ms=None, cpu_some_ms=None, cpu_ms=None)
    if len(window) >= 2:
        first, last = window[0], window[-1]
        row["covered_ms"] = (last["monotonic_ns"] - first["monotonic_ns"])/1e6
        for key, fn in (("io_full_ms", lambda s: s["pressure_us"]["io"]["full"]),
                        ("cpu_some_ms", lambda s: s["pressure_us"]["cpu"]["some"]),
                        ("cpu_ms", lambda s: s["cpu"]["cgroup"]["usage_usec"])):
            value = fn(last) - fn(first)
            check(value >= 0, "non-monotone cgroup counter")
            row[key] = value/1000
    return row


def generations(folder, run):
    raw = (folder / "result.json").read_bytes()
    result = json.loads(raw)
    check(sha256(raw).hexdigest() == run["result_sha256"] and result["status"] == "PASS"
          and result["graph_id"] == run["digest"] and result["variant"] == folder.name,
          "unmatched PaTR receipt")
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        samples = [json.loads(line) for line in stream]
    check(len(samples) == result["host_monitor_samples"]
          and all(a["monotonic_ns"] < b["monotonic_ns"] for a, b in zip(samples, samples[1:])),
          "incomplete monitor")
    tools = [e for e in result["events"] if e["kind"] == "TOOL"]
    check(len(tools) == int(run["tool_count"]) == 32, "unexpected data PaTR shape")
    for stage in range(4):
        publish, solve = [], []
        for lane in range(4):
            name = f"g{stage}p{lane}"
            a, b = sorted((e for e in tools if e["branch_id"] == name), key=lambda e: e["start_ns"])
            check(a["end_ns"] <= b["start_ns"], "overlapping tools in one VM")
            publish.append(a)
            solve.append(b)
        row = {k: run[k] for k in ("graph", "round", "arm")}
        row["wave"] = stage + 1
        for group, items in (("publish", publish), ("solve", solve)):
            times = [e["elapsed_ns"] for e in items]
            row[group + "_mean_ms"] = mean(times)/1e6
            row[group + "_max_ms"] = max(times)/1e6
        yield dict(row, **overlap(publish, samples, result["rollout_start_monotonic_ns"]))


def report(base, runs, tasks=EXPLORE_TASKS):
    with (BRANCH_GPT_DIR / "digests.csv").open() as stream:
        ids = {r["task"] + "-branch-patr": r["digest"] for r in csv.DictReader(stream)
               if r["task"] in tasks and r["strategy"] == "branch-patr"}
    with runs.open() as stream:
        rows = [r for r in csv.DictReader(stream) if r["graph"] in ids]
    keys = {(r["graph"], r["round"], r["arm"]) for r in rows}
    check(len(rows) == len(keys) == len(tasks)*len(ROUNDS)*2 and
          keys == {(g, rnd, arm) for g in ids for rnd in ROUNDS for arm in "SI"}, "missing PaTR pair")
    out = []
    for run in rows:
        label, rnd, arm = run["graph"], run["round"], run["arm"]
        check(run["digest"] == ids[label], "wrong PaTR input")
        variant = "C" if arm == "I" else "S"
        folders = base.glob(f"{rnd}-{label}-{variant}*/replay/{label}/{variant}")
        folder, = [f for f in folders if sha256((f / "result.json").read_bytes()).hexdigest() == run["result_sha256"]]
        out.extend(generations(folder, run))
    return sorted(out, key=lambda r: (r["graph"], r["round"], r["arm"], r["wave"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("runs", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--tasks", choices=EXPLORE_TASKS, nargs="+", default=EXPLORE_TASKS)
    args = parser.parse_args()
    rows = report(args.base, args.runs, args.tasks)
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: round(v, 6) if isinstance(v, float) else v for k, v in row.items()})
