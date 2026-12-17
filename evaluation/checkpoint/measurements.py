"""Cross-check event order and derive per-cut measurements."""
from hashlib import sha256
import json
from evaluation.workloads.runner import metrics
from evaluation.workloads.runner.events import check

MIB = 2**20


def feedback_sha256(events):
    # Concurrent branches have no common total order. Keep order inside each branch.
    ops = [(e["branch_id"], e["kind"], e["feedback_id"])
           for e in sorted(events, key=lambda e: e["branch_id"]) if "feedback_id" in e]
    return sha256(json.dumps(ops, separators=(",", ":")).encode()).hexdigest()


def cuts(receipt):
    saves = [e for e in receipt["events"] if e["kind"] == "SNAPSHOT"]
    for e, row in zip(saves, metrics.cuts(receipt), strict=True):
        if "dax" in e:
            c = e["dax"]["capture"]
            for key in ("native_checkpoint_ns", "handoff_budget_us", "handoff_budget_exhausted",
                        "handoff_compact", "freeze_start", "freeze_end", "payload_copy_bytes",
                        "incremental_seal", "handoff_enabled", "handoff_min_bytes"):
                row[key] = c[key]
            row["compaction"] = bool(c["compaction"])
            row["pinned_upper_owners"] = e.get("pinned_upper_owners")
            row["wire_bytes"] = sum(row[f"{k}_{direction}_bytes"] for k in ("ranges", "handoff")
                                    for direction in ("tx", "rx"))
            row["writeback_bytes"] = c["freeze_end"] - c["freeze_start"]
        yield dict(start_s=(e["create_start_ns"] - receipt["rollout_start_monotonic_ns"]) / 1e9, **row)


def curve(receipt, folder):
    """Keep the sample with maximum current in each one-second bin, never sum RSS."""
    origin = receipt["rollout_start_monotonic_ns"]
    bins = {}
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        for line in stream:
            sample = json.loads(line)
            t = sample["monotonic_ns"] - origin
            if not 0 <= t <= receipt["elapsed_ns"]:
                continue
            bucket = t // 10**9
            if bucket not in bins or bins[bucket]["memory_current"] < sample["memory_current"]:
                bins[bucket] = sample
    check(bins, "missing host memory curve")
    for sample in bins.values():
        t = sample["monotonic_ns"] - origin
        event = [e for e in receipt["events"] if e["start_ns"] <= t < e["end_ns"]]
        stats = sample["memory_stat"]
        yield dict(time_s=t / 1e9, current_mib=sample["memory_current"] / MIB,
                   high_water_mib=sample["memory_peak"] / MIB,
                   events=" ".join(e["branch_id"] + "/" + e["kind"] for e in event),
                   **{k + "_mib": stats[k] / MIB for k in (
                       "anon", "file", "kernel", "pagetables", "file_dirty", "file_writeback")})
