"""Partition the ten stopped AgentENV/combined file runs. Emit aggregates only."""
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys

MEASUREMENTS = Path(__file__).resolve().parents[1] / "parity/measurements.csv"
ARMS = {"upstream": "A", "combined": "C"}
CASES = ("pread", "mmap", "shuffle", "write", "random")


def check(value, reason):
    if not value:
        raise ValueError(reason)


def inside_gap(folder, start, end):
    """Only use pairs of CPU samples strictly inside the gap. No extrapolation."""
    with (folder / "monitor/host-timeseries.jsonl").open() as src:
        samples = [c for line in src if start < (c := json.loads(line)["cpu"])["monotonic_ns"] < end]
    if len(samples) < 2:
        return len(samples), None, None
    first, last = samples[0], samples[-1]
    return (len(samples), last["monotonic_ns"] - first["monotonic_ns"],
            last["cgroup"]["usage_usec"] - first["cgroup"]["usage_usec"])


def intervals(root, row):
    arm, case = row["arm"], row["case"]
    folder = root / ("match-" + ARMS[arm]) / "files" / case
    return partition(folder, row)


def partition(folder, row):
    """Partition one stopped file graph, irrespective of the batch layout."""
    arm, case = row["arm"], row["case"]
    raw = (folder / "result.json").read_bytes()
    check(sha256(raw).hexdigest() == row["result"], "receipt digest mismatch")
    result = json.loads(raw)
    check(result["status"] == "PASS" and result["graph_id"] == row["graph"]
          and result["build_id"] == row["build"] and result["wait"] == "zero"
          and result["elapsed_ns"] == int(row["elapsed_ns"]), "wrong run")
    events = {(e["kind"], e["branch_id"]): e for e in result["events"]}
    check(len(events) == len(result["events"]), "duplicated event")
    boot = events["START", "base"]
    s0, s1 = events["SNAPSHOT", "base"], events["SNAPSHOT", "writer"]
    r0, r1 = events["RETIRE", "base"], events["RETIRE", "writer"]
    fw = events["FORK", "writer"]
    pair = [events["FORK", k] for k in ("left", "right")]
    exits = [events["RETIRE", k] for k in ("left", "right")]
    first = min(e["start_ns"] for e in pair)
    ready = max(e["end_ns"] for e in pair)
    exit_start = min(e["start_ns"] for e in exits)
    exit_end = max(e["end_ns"] for e in exits)
    for group in (pair, exits):
        check(max(e["start_ns"] for e in group) <= min(e["end_ns"] for e in group),
              "expected overlapping siblings")
    start, = (e for e in result["lifecycle"] if e["operation"] == "start")
    reads = int(row["left_total_ns"]) + int(row["right_total_ns"])
    write = int(row["write_total_ns"])
    # Execution between the sibling barriers includes serial reads and both
    # commands. The guest windows are contained in it and counted exactly once.
    wall = dict(
        cold_request=start["start_request_ns"],
        cold_prepare=start["start_prepare_ns"],
        cold_other=boot["elapsed_ns"] - start["start_request_ns"] - start["start_prepare_ns"],
        fixture=s0["start_ns"] - boot["end_ns"],
        base_create=s0["create_ns"],
        base_post=s0["elapsed_ns"] - s0["create_ns"],
        base_gap=r0["start_ns"] - s0["end_ns"],
        writer_fork=fw["elapsed_ns"],
        write_window=write,
        writer_other=s1["start_ns"] - fw["end_ns"] - write,
        writer_create=s1["create_ns"],
        writer_post=s1["elapsed_ns"] - s1["create_ns"],
        writer_gap=r1["start_ns"] - s1["end_ns"],
        sibling_fork=ready - first,
        read_windows=reads,
        readers_other=exit_start - ready - reads,
        retire=r0["elapsed_ns"] + r1["elapsed_ns"] + exit_end - exit_start,
        barriers_release=(boot["start_ns"] + (fw["start_ns"] - r0["end_ns"])
                          + (first - r1["end_ns"]) + (result["elapsed_ns"] - exit_end)),
    )
    check(min(wall.values()) >= 0 and sum(wall.values()) == result["elapsed_ns"], "time accounting")
    origin = result["rollout_start_monotonic_ns"]
    count, span, cpu = inside_gap(folder, origin + s0["end_ns"], origin + r0["start_ns"])
    return dict(arm=arm, case=case, **{k + "_ns": v for k, v in wall.items()},
                elapsed_ns=result["elapsed_ns"], gap_samples=count, gap_sample_span_ns=span,
                gap_sample_cpu_us=cpu)


def main(root):
    with MEASUREMENTS.open() as f:
        records = [r for r in csv.DictReader(f) if r["arm"] in ARMS]
    check(len(records) == len(ARMS) * len(CASES), "unexpected sample count")
    rows = []
    for case in CASES:
        pair = [r for r in records if r["case"] == case]
        check(len(pair) == 2 and {r["arm"] for r in pair} == ARMS.keys()
              and len({r["graph"] for r in pair}) == 1, "unpaired graph")
        rows.extend(intervals(root, r) for r in pair)
    table = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]), lineterminator="\n")
    table.writeheader()
    table.writerows(rows)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
