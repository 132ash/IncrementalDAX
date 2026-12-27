"""Audit a private S/I replay and return shareable metrics without run identities."""
from math import isclose
from pathlib import Path
from statistics import mean

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.runner.backends import READAHEAD_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import G, percentile
from evaluation.workloads.runner.policy import EXPLORE_CAPS, graph_path
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.waves import memory_bins
from improvements.firstread.scripts.audit import indexed, measure, read, rollout
from improvements.tail.scripts.audit import backing, pressure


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


def counters(r, samples):
    """I/O and PSI deltas use both monitor endpoints. io.stat sums all device rows."""
    start, end = samples[0], samples[-1]
    check(r["io_delta"] == {k: v - start["io_stat"].get(k, 0) for k, v in end["io_stat"].items()}
          and r["major_faults"] == end["memory_stat"]["pgmajfault"] - start["memory_stat"]["pgmajfault"],
          "monitor counters differ from receipt")
    some = {name + "_some_s": pressure(samples, name) for name in ("io", "cpu")}
    check(None not in some.values(), "incomplete pressure counters")
    return dict(**some, majfaults=r["major_faults"], cpu_s=r["host_total_cpu"]["cgroup_usage_usec"] / 1e6)


def policy(folder, r):
    batch = folder.parents[2]
    target = read(batch / "target.json")
    source = Path(target.get("repeat_of", batch))
    if "repeat_of" in target:
        check(target == dict(read(source / "target.json"), repeat_of=str(source),
                             runtime_root=str(batch / "runtime")), "repeat configuration drift")
    key, root, _ = backing(folder)
    check((key, root) == (r["prepared_cache_key"], r["prepared_cache_root"])
          and Path(root).parent == source / "prepared-caches" / r["backend"]
          and r["host_cache_policy"] == "zero-residency-v1", "wrong prepared cache")
    enabled = folder.name == "C"
    expected = {"handoff_mode": "3", "discard_handoff": "Y"} if enabled else {}
    env = r["evidence"]["services"]["server"]["env"]
    check(r["switches"] == expected
          and env["IDAX_INCREMENTAL_DAX"] == env["IDAX_CAPTURE_HANDOFF"] == ("on" if enabled else "off")
          and all(e["dax"]["capture"]["handoff_enabled"] is enabled for e in r["events"]
                  if e["kind"] == "SNAPSHOT"), "handoff policy mismatch")
    stats = rollout.rows(folder / "host-source.jsonl")
    check(stats and all((v["stats"]["base_normal"], v["stats"]["base_failed"]) == (1, 0)
                        for v in stats), "base readahead not confirmed")


def timings(folder, r):
    start, = (v for v in r["lifecycle"] if v["operation"] == "start")
    event, = (e for e in r["events"] if e["kind"] == "START")
    shell, phases = start["shell_phases_ns"], start["start_phases_ns"]
    check(set(shell) == {"upload", "launch", "ready"} and min(shell.values()) >= 0
          and sum(shell.values()) <= phases["shell"] and sum(phases.values()) == start["start_prepare_ns"]
          and start["start_request_ns"] + start["start_prepare_ns"] <= event["elapsed_ns"],
          "inconsistent start accounting")
    feedback = {f["event"]: f["actual"] for f in rollout.rows(folder / "feedback.jsonl")}
    tools = [e for e in r["events"] if e["kind"] == "TOOL"]
    observations = [feedback[e["event_id"]] for e in tools]
    check(all(0 < v["rpc_ns"] <= e["elapsed_ns"] and v["tool_wall_ns"] > 0
              for e, v in zip(tools, observations)), "missing or inconsistent tool timings")
    cold = read(folder / "pre-run-backing-residency.json")
    check(cold["checked_ns"] >= cold["started_ns"], "invalid cold-check duration")
    return dict(request_s=start["start_request_ns"] / 1e9, shell_s=phases["shell"] / 1e9,
                cold_check_ms=(cold["checked_ns"] - cold["started_ns"]) / 1e6,
                service_close_ms=r["service_close_ns"] / 1e6,
                **{f"shell_{k}_s": ns / 1e9 for k, ns in shell.items()},
                rpc_mean_ms=mean(v["rpc_ns"] for v in observations) / 1e6,
                guest_mean_ms=mean(v["tool_wall_ns"] for v in observations) / 1e6)


def event_times(events):
    """Per-graph nearest ranks and event sums, including overlaps between siblings."""
    tools = [e for e in events if e["kind"] == "TOOL"]
    children = [e for e in tools if not e["branch_id"].startswith("cut")]
    first = [e["restore_to_first_ns"] for e in tools if "restore_to_first_ns" in e]
    forks = [e for e in events if e["kind"] == "FORK"]
    snapshots = [e for e in events if e["kind"] == "SNAPSHOT"]
    retired = [e for e in events if e["kind"] == "RETIRE"]
    parents = {e["branch_id"] for e in snapshots}
    exits = [e["exit_ns"] for e in retired if e["branch_id"] in parents]
    check(len(first) == len(forks) == 11 and len(exits) == len(snapshots) and len(retired) == 12,
          "missing branch timing")
    return dict(tool_p50_ms=percentile([e["elapsed_ns"] for e in tools], .5)/1e6,
                child_p50_ms=percentile([e["elapsed_ns"] for e in children], .5)/1e6,
                first_p50_ms=percentile(first, .5)/1e6,
                snapshot_sum_ms=sum(e["elapsed_ns"] for e in snapshots)/1e6,
                parent_exit_sum_ms=sum(exits)/1e6,
                fork_sum_ms=sum(e["elapsed_ns"] for e in forks)/1e6)


def check_handoff(row, enabled, *, allow_empty=False):
    check(row["journal_errors"] == 0 and row["discard_acked"] is not None,
          "missing counters or handoff error")
    installed = row["installed"]
    check(installed == row["incremental"] and (installed > 0 or allow_empty if enabled else installed == 0)
          and 0 <= row["discard_acked"] <= row["installed"], "inconsistent handoff counters")


def audit_run(folder, manifest, caps=EXPLORE_CAPS, *, expected_build=READAHEAD_BUILD):
    name = folder.parent.name
    flags = manifest["standard_kvm"]
    check(name in caps and folder.name in ("S", "C")
          and manifest["build_id"] == build_identity(manifest) and flags["build"] == expected_build
          and all(flags[k] is True for k in ("base", "firstread", "indexed")), "wrong graph, arm or build")
    r = read(folder / "result.json")
    # Includes cold residency, readbacks, raw feedback, ancestry, VM exits and cleanup.
    indexed.validate(folder, r, read_graph(graph_path(name)), manifest, profile=(1, 4096, caps[name]))
    policy(folder, r)
    row = measure(folder, r, name)
    check(not r["memory_events"]["max"] and row["cap_hits"] == 0, "cap hit")
    # In code tasks the only checkout edits may belong to unsaved leaf VMs.
    check_handoff(row, folder.name == "C", allow_empty=name.startswith(("django-agent-", "xarray-agent-")))
    samples = rollout.rows(folder / "monitor/host-timeseries.jsonl")
    row.update(memory_window(r, samples))
    row.update(counters(r, samples))
    row.update(timings(folder, r))
    row.update(event_times(r["events"]))
    row.update(digest=r["graph_id"], build=r["build_id"], result_sha256=rollout.digest(folder / "result.json"))
    return row
