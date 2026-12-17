"""Per-event latency, guest I/O and memory accounting."""
import json
from math import isclose
from evaluation.workloads.runner import metrics
from evaluation.workloads.runner.events import check, number

JOURNAL = (
    "unique", "repeat", "invalid", "missed", "bytes", "peak", "submit", "complete", "reject",
    "reuse", "map", "lookup", "query", "candidate", "resident", "resolved", "installed", "errors",
)


def unique(events, kind):
    rows = [e for e in events if e["kind"] == kind]
    index = {e["branch_id"]: e for e in rows}
    check(len(index) == len(rows), "duplicate " + kind)
    return index


def timeline(receipt):
    """Keep parallel spans and isolate handle creation and VM deletion inside them."""
    for e in receipt["events"]:
        start, end = e["start_ns"], e["end_ns"]
        check(0 <= start <= end <= receipt["elapsed_ns"], "event outside trial")
        inner = {"SNAPSHOT": "create_ns", "RETIRE": "exit_ns"}.get(e["kind"])
        if inner:
            check(0 <= e[inner] <= end - start, "inner cost outside event")
        yield dict(branch=e["branch_id"], kind=e["kind"], index=e.get("index"),
                   start_ns=start, end_ns=end, create_ns=e.get("create_ns"), exit_ns=e.get("exit_ns"))


def guest_io(events, vms):
    """Sample each new ublk generation once, including boot, freeze and all tools."""
    totals = {}
    seen = set()
    for e in unique(events, "RETIRE").values():
        disk = e["root_end"]
        seq = disk["diskseq"]
        check(seq == vms[e["sandbox_id"]]["diskseq"] and seq > 0 and seq not in seen,
              "changed or duplicate guest root")
        seen.add(seq)
        for kind in ("read", "write"):
            sectors = number(disk[kind + "_sectors"], "root sectors")
            totals[kind] = totals.get(kind, 0) + sectors
    check(len(seen) == len(vms), "missing guest root totals")
    return {"guest_root_" + k + "_mib": sectors * 512 / metrics.M for k, sectors in totals.items()}


def memory_rows(folder, receipt):
    """Preserve the actual integration endpoints, including the start and end samples."""
    samples = []
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        for line in stream:
            s = json.loads(line)
            samples.append(dict(
                time_ns=s["monotonic_ns"] - receipt["rollout_start_monotonic_ns"],
                current_bytes=s["memory_current"], peak_bytes=s["memory_peak"],
                **{k + "_bytes": s["memory_stat"][k] for k in ("anon", "file", "kernel", "pagetables")},
            ))
    check(len(samples) == receipt["host_monitor_samples"] and len(samples) >= 2
          and samples[0]["time_ns"] <= 0 < receipt["elapsed_ns"] <= samples[-1]["time_ns"],
          "incomplete memory samples")
    total = 0
    for a, b in zip(samples, samples[1:]):
        dt = b["time_ns"] - a["time_ns"]
        check(dt > 0, "unordered memory samples")
        total += (a["current_bytes"] + b["current_bytes"]) * dt
    check(isclose(total / 2e9 / metrics.G, receipt["memory_gib_seconds"])
          and max(s["peak_bytes"] for s in samples) == receipt["memory_peak_bytes"],
          "memory summary mismatch")
    return samples
