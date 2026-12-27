"""Attribute elapsed time, cgroup memory and VM events to replay waves."""
from bisect import bisect_right
from collections import Counter
from itertools import pairwise
from math import isclose

from .events import check
from .metrics import G, cuts, forks

PHASES = ("task_ns", "save_ns", "exit_ns", "tail_ns")


def memory_bins(samples, origin, boundaries):
    """Half-open bins, with the two unbounded ends clipped to observed samples."""
    times = [s["monotonic_ns"] - origin for s in samples]
    bins = [dict(samples=0, covered_ns=0, gib_s=0.) for _ in range(len(boundaries) + 1)]
    for stamp, sample in zip(times, samples):
        out = bins[bisect_right(boundaries, stamp)]
        out["samples"] += 1
        if sample["memory_current"] > out.get("peak_B", -1):
            out.update(peak_B=sample["memory_current"], at_ns=stamp)
            for k in ("anon", "file", "kernel"):
                out[k+"_B"] = sample["memory_stat"].get(k)
    for i, (start, end) in enumerate(zip(times, times[1:])):
        check(start < end, "non-monotonic samples")
        first, last = samples[i]["memory_current"], samples[i+1]["memory_current"]
        slope = (last - first) / (end - start)
        left = start
        j = bisect_right(boundaries, left)
        while left < end:
            right = min(end, boundaries[j]) if j < len(boundaries) else end
            bins[j]["covered_ns"] += right - left
            bins[j]["gib_s"] += (first + slope * ((left-start) + (right-start))/2) * (right-left) / G / 1e9
            left = right
            j += 1
    check(sum(b["covered_ns"] for b in bins) == times[-1] - times[0], "lost monitoring interval")
    return bins


def memory_window(r, samples):
    """Clip memory.current to graph time. Keep the full memory.peak and its time bounds."""
    origin, elapsed = r["rollout_start_monotonic_ns"], r["elapsed_ns"]
    check(len(samples) == r["host_monitor_samples"] >= 2 and samples[0]["boundary"] == "start"
          and samples[-1]["boundary"] == "end", "incomplete host monitor")
    pre, graph, post = memory_bins(samples, origin, [0, elapsed])
    check(graph["covered_ns"] == elapsed > 0 and graph["samples"]
          and isclose(pre["gib_s"] + graph["gib_s"] + post["gib_s"], r["memory_gib_seconds"],
                      rel_tol=1e-12), "missing graph coverage or inconsistent integral")
    stamps = [v["monotonic_ns"] - origin for v in samples]
    peaks = [v["memory_peak"] for v in samples]
    check(all(a <= b for a, b in zip(peaks, peaks[1:])) and peaks[-1] == r["memory_peak_bytes"],
          "cgroup peak reset or mismatch")
    # memory.peak is cumulative since cgroup creation. The peak could already
    # exist at the first sample or first become visible after the graph ended.
    pos = peaks.index(peaks[-1])
    lo, hi = stamps[pos - 1] if pos else None, stamps[pos]
    return dict(gib_s=graph["gib_s"], avg_gib=graph["gib_s"] / (elapsed / 1e9),
                monitor_gib_s=r["memory_gib_seconds"], samples=len(samples),
                pre_ms=pre["covered_ns"] / 1e6, post_ms=post["covered_ns"] / 1e6,
                max_sample_ms=max(b - a for a, b in zip(stamps, stamps[1:])) / 1e6,
                peak_gib=peaks[-1] / G, sampled_peak_gib=graph["peak_B"] / G,
                **{f"sampled_{k}_gib": graph[k + "_B"] / G for k in ("anon", "file", "kernel")
                   if graph[k + "_B"] is not None},
                peak_lo_ms=None if lo is None else lo / 1e6, peak_hi_ms=hi / 1e6,
                peak_ambiguous=int(lo is None or lo < 0 or hi > elapsed))


def monitor(tables, meta, data, series):
    """Check the complete sampler window before splitting it into waves."""
    r, waves = data["r"], data["waves"]
    start = r["rollout_start_monotonic_ns"]
    spans = memory_bins(series, start, [w["begin"] for w in waves] + [r["elapsed_ns"]])
    check(len(series) == r["host_monitor_samples"] and series[0]["boundary"] == "start"
          and series[-1]["boundary"] == "end" and max(t["memory_peak"] for t in series) == r["memory_peak_bytes"]
          and isclose(sum(s["gib_s"] for s in spans), r["memory_gib_seconds"], rel_tol=1e-12),
          "monitor mismatch")
    for name, span in zip(["pre", *range(1, len(waves)+1), "post"], spans):
        tables["memory"].append(dict(meta, wave=name, **span))
    return dict(samples=len(series), first_ns=series[0]["monotonic_ns"] - start,
                last_minus_end_ns=series[-1]["monotonic_ns"] - start - r["elapsed_ns"],
                peak_at_start=series[0]["memory_peak"] == r["memory_peak_bytes"])


def duration(e):
    return e["elapsed_ns"] / 1e6


def span(group):
    if group:
        return (max(e["end_ns"] for e in group) - min(e["start_ns"] for e in group)) / 1e6


def timeline(tables, meta, data):
    """Join the validated wave boundaries to their start, restore and save events."""
    r, waves = data["r"], data["waves"]
    pids = {v["sandbox_id"]: v["pid"] for v in r["evidence"]["vms"]}
    info = {v["sandbox_id"]: v for v in r["lifecycle"] if v["operation"] in ("start", "fork")}
    saves = {s["branch"]: s for s in cuts(r)}
    restores = {f["branch"]: f for f in forks(r)}
    first = {e["branch_id"]: e for e, _ in data["actions"].values() if "restore_to_first_ns" in e}
    for w in waves:
        wave = dict(meta, wave=w["wave"])
        starts = [e for e in w["entries"] if e["kind"] == "START"]
        children = [e for e in w["entries"] if e["kind"] == "FORK"]
        siblings = Counter(e["parent_branch_id"] for e in children)
        last_save = max((e["end_ns"] for e in w["saves"]), default=None)
        exits = {e["branch_id"]: e for e in w["exits"]}
        tables["waves"].append(dict(wave, width=len(w["entries"]), begin_ns=w["begin"], end_ns=w["end"],
            **{k:w[k] for k in PHASES}, saves=len(w["saves"]), releases=w["releases"], held=w["held"],
            last_save_to_exit_ns=min(e["start_ns"] for e in w["exits"])-last_save if last_save else None,
            start_span_ms=span(starts), fork_span_ms=span(children),
            slow_fork=max(children, key=duration)["branch_id"] if children else None,
            slow_fork_ms=max(map(duration, children), default=None)))
        for e in w["entries"]:
            b = e["branch_id"]
            life = info.pop(e["sandbox_id"])
            row = dict(wave, branch=b)
            if e["kind"] == "START":
                req, prep = life["start_request_ns"], life["start_prepare_ns"]
                rest = e["elapsed_ns"] - req - prep
                check(life["operation"] == "start" and rest >= 0, "start lifecycle")
                tables["starts"].append(dict(row, start_ms=duration(e), request_ms=req/1e6,
                                             prepare_ms=prep/1e6, rest_ms=rest/1e6))
            else:
                f = restores[b]
                req, conn, ready = (life[k+"_ns"] for k in ("restore_request", "reconnect", "executable_ready"))
                check(life["operation"] == "fork" and life["snapshot_id"] == e["snapshot_id"]
                      and req + conn <= ready <= e["elapsed_ns"], "restore lifecycle")
                stats = data["counters"].get(pids[e["sandbox_id"]])
                tables["restores"].append(dict(row, parent=f["parent"], depth=f["depth"],
                    same_parent_in_wave=siblings[f["parent"]], request_ms=req/1e6, reconnect_ms=conn/1e6,
                    ready_ms=ready/1e6, fork_ms=duration(e), rest_ms=(e["elapsed_ns"]-ready)/1e6,
                    prefault_B=stats["restore"][1] if stats else None,
                    to_first_ms=f["first_ms"], first_tool_ms=duration(first[b]) if b in first else None,
                    first_read_B=f["first_read_bytes"], first_write_B=f["first_write_bytes"]))
        for e in w["saves"]:
            b = e["branch_id"]
            s, retire = saves[b], exits[b]
            entry = dict(wave, branch=b, source="restored" if b in restores else "initial")
            tables["saves"].append(dict(entry, create_ms=s["create_ms"], snapshot_ms=duration(e),
                rest_ms=duration(e)-s["create_ms"], ram_B=s["ram_bytes"],
                to_retire_ms=(retire["start_ns"]-e["end_ns"])/1e6, retire_ms=duration(retire), exit_ms=s["exit_ms"]))
            if meta["arm"] == "C":
                stages = ("freeze_ns", "pre_sync_ns", "freeze_ioctl_ns", "seal_ns", "handoff_ns", "ram_scan_ns",
                          "ram_export_ns", "ram_sync_ns", "ram_publish_ns", "artifact_publish_ns")
                tables["capture"].append(dict(entry, installed_pages=s["installed_pages"],
                    **{k[:-2]+"ms":s[k]/1e6 for k in stages if s.get(k) is not None}))
    check(not info, "unmatched starts or restores")


def curve(samples, origin, elapsed):
    """Clip the polyline to the replay. Mark scan increases at observation time."""
    check(samples[0]["monotonic_ns"] <= origin < origin + elapsed <= samples[-1]["monotonic_ns"],
          "monitor does not cover replay")
    seconds, gib, scans = [], [], []
    for left, right in pairwise(samples):
        a, b = left["monotonic_ns"] - origin, right["monotonic_ns"] - origin
        check(a < b, "non-monotonic samples")
        if b <= 0 or a >= elapsed:
            continue
        if b <= elapsed and right["memory_stat"]["pgscan"] > left["memory_stat"]["pgscan"]:
            scans.append(b / 1e9)
        start, end = left["memory_current"], right["memory_current"]
        stop = min(b, elapsed)
        for t in ((0, stop) if a <= 0 else (stop,)):
            seconds.append(t / 1e9)
            gib.append((start + (end-start) * (t-a) / (b-a)) / G)
    return seconds, gib, scans


def split_task(wave):
    """Time to the last START or FORK completion, then time to save or exit."""
    spans = [wave[k+"_span_ms"] for k in ("start", "fork")]
    check(sum(bool(x) for x in spans) == 1, "need exactly one launch type per wave")
    start, fork = [round(float(x or 0)*1e6) for x in spans]
    remaining = int(wave["task_ns"]) - start - fork
    check(min(start, fork, remaining) >= 0, "launch outside task")
    return dict(start=start, fork=fork, after_launch=remaining)
