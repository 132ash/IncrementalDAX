"""Audit private cold replay receipts and align stalls with serial phases."""
import argparse
from importlib import import_module
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.setup.sparse_build import changed
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import graph_path
from evaluation.workloads.runner.run import read_graph
from improvements.firstread.scripts.audit import indexed, measure, read, rollout

disk = import_module("improvements.standard-kvm.scripts.disk")
FRESH = ("ra1", "orig1", "orig2", "ra2")
REPEATS = ("orig1-repeat", "ra1-repeat", "ra2-repeat", "orig2-repeat")
GRAPHS = ("sqlite-explore-bpo", "tokens-explore-tvcache")


def pressure(rows, resource):
    """Do not impute zero for a missing PSI counter or an unsampled interval."""
    if len(rows) < 2:
        return None
    try:
        start, end = (r["pressure_us"][resource]["some"] for r in (rows[0], rows[-1]))
    except KeyError:
        return None
    check(end >= start, "counter reset")
    return (end - start) / 1e6


def phases(folder, r, monitor, key):
    origin = r["rollout_start_monotonic_ns"]
    samples = read(folder / "diagnose.json") if (folder / "diagnose.json").exists() else []
    trace = folder / "disk.json"
    if trace.exists():
        counts, reads = disk._read_trace(trace)
        check(counts["parse_audited"] and all(v[1] == "R" for v in reads), "not a read trace")
    for e in r["events"]:
        if e["kind"] == "START":
            name = "start"
        elif e["kind"] == "TOOL" and e["branch_id"].startswith("cut"):
            name = e["branch_id"]
        else:
            continue
        start, end = e["start_ns"], e["end_ns"]
        points = [v for v in monitor if start <= v["monotonic_ns"] - origin < end]
        check(len(points) >= 2, "phase too short to measure")
        first, last = points[0], points[-1]
        row = dict(**key, phase=name, seconds=(end-start)/1e9,
                   sampled_s=(last["monotonic_ns"]-first["monotonic_ns"])/1e9,
                   cpu_s=(last["cpu"]["cgroup"]["usage_usec"]-first["cpu"]["cgroup"]["usage_usec"])/1e6,
                   majfaults=last["memory_stat"]["pgmajfault"]-first["memory_stat"]["pgmajfault"],
                   io_some_s=pressure(points, "io"), cpu_some_s=pressure(points, "cpu"))
        if samples:
            obs = [x for x in samples if start <= x[0]-origin < end]
            check(len(obs) >= 2, "missing probe samples")
            row.update(probe_sampled_s=(obs[-1][0]-obs[0][0])/1e9,
                       probe_io_some_s=(obs[-1][1][0]-obs[0][1][0])/1e6,
                       probe_cpu_some_s=(obs[-1][2][0]-obs[0][2][0])/1e6,
                       filemap_stacks=sum("filemap_fault" in stack for x in obs for _, stack in x[5]))
        if trace.exists():
            row.update(read_union_s=disk._coverage(reads, start, end)/1000,
                       slow_union_s=disk._coverage(reads, start, end, 5_000_000)/1000,
                       **{k: counts[k] for k in disk.MISSES})
        yield row


def backing(folder):
    receipt = read(folder / "prepared-cache.json")
    files = sorted((f["device"], f["inode"], f["size"], f["mtime_ns"])
                   for f in receipt["files"] if f["shared"])
    check(files, "no shared payload")
    return receipt["prepared_cache_key"], receipt["prepared_cache_root"], files


def audit(folder, manifests):
    graph = read_graph(graph_path(folder.parent.name))
    r = read(folder / "result.json")
    batch = folder.parents[2].name
    build = "readahead" if batch.startswith("ra") else "firstread"
    indexed.validate(folder, r, graph, manifests[build], profile=(1, 4096, 12))
    if batch.endswith("-repeat"):
        source = folder.parents[3] / batch.removesuffix("-repeat")
        target = read(folder.parents[2] / "target.json")
        check(target == dict(read(source / "target.json"), repeat_of=str(source),
                             runtime_root=str(folder.parents[2] / "runtime"))
              and backing(folder) == backing(source / "replay" / folder.parent.name / folder.name),
              "repeat changed a backing inode or setting")
    expected = {"handoff_mode": "3", "discard_handoff": "Y"} if folder.name == "C" else {}
    check(r["switches"] == expected, "handoff policy drift")
    stats = rollout.rows(folder / "host-source.jsonl")
    if build == "readahead":
        check(stats and all((v["stats"]["base_normal"], v["stats"]["base_failed"]) == (1, 0)
                            for v in stats), "base readahead not confirmed")
    monitor = rollout.rows(folder / "monitor/host-timeseries.jsonl")
    check(len(monitor) == r["host_monitor_samples"] and monitor[0]["boundary"] == "start"
          and monitor[-1]["boundary"] == "end", "missing monitor samples")
    key = dict(batch=batch, graph=folder.parent.name, arm="I" if folder.name == "C" else "S")
    timing = measure(folder, r, key["graph"])
    fields = ("seconds", "start_s", "prefix_tool_s", "tool_mean_ms", "child_ms", "child_p95_ms",
              "peak_gib", "avg_gib", "gib_s", "read_ios", "read_mib", "write_mib",
              "passed", "ends", "cap_hits", "journal_errors")
    check(not timing["cap_hits"] and not timing["journal_errors"], "cap hit or handoff failure")
    start, = (v for v in r["lifecycle"] if v["operation"] == "start")
    shell = start.get("shell_phases_ns", {})
    row = dict(**key, **{k: timing[k] for k in fields}, request_s=start["start_request_ns"]/1e9,
               shell_s=start["start_phases_ns"]["shell"]/1e9,
               **{f"shell_{k}_s": ns/1e9 for k, ns in shell.items()},
               majfaults=r["major_faults"], io_some_s=pressure(monitor, "io"),
               cpu_some_s=pressure(monitor, "cpu"), digest=r["graph_id"], build=r["build_id"],
               result_sha256=rollout.digest(folder / "result.json"))
    if batch != "probe":
        check(set(shell) == {"upload", "launch", "ready"}
              and sum(shell.values()) <= start["start_phases_ns"]["shell"]
              and row["io_some_s"] is not None, "incomplete timing data")
    return row, list(phases(folder, r, monitor, key))


def main(base, out):
    manifests = {k: read(base / (k + ".json")) for k in ("firstread", "readahead")}
    original, new = manifests.values()
    check(all(build_identity(m) == m["build_id"] for m in manifests.values())
          and original["standard_kvm"]["build"] == "standard-kvm-firstread"
          and new["standard_kvm"] == dict(original["standard_kvm"], build="standard-kvm-readahead", base=True)
          and changed(new["artifacts"], original) == {"firecracker"}, "unexpected build diff")
    runs, windows = [], []
    for batch in ("probe", *FRESH, *REPEATS):
        paths = list((base / batch / "replay").glob("*/*/result.json"))
        if batch != "probe":
            expected = [(g, a) for g, arms in zip(GRAPHS, ("CS", "SC") if batch.removesuffix("-repeat").endswith("1")
                                                  else ("SC", "CS")) for a in arms]
            paths.sort(key=lambda p: read(p)["rollout_start_monotonic_ns"])
            check([(p.parent.parent.name, p.parent.name) for p in paths] == expected, "incomplete pair/order")
        else:
            paths.sort()
        for file in paths:
            run, phases_for_run = audit(file.parent, manifests)
            runs.append(run)
            windows.extend(phases_for_run)
    check(len(set(row["result_sha256"] for row in runs)) == len(runs), "duplicate run")
    out.mkdir(exist_ok=False)
    for name, rows in (("runs", runs), ("phases", windows)):
        dump(out / (name + ".csv"), [r for r in rows if r["batch"] != "probe"])
        dump(out / ("probe_" + name + ".csv"), [r for r in rows if r["batch"] == "probe"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    main(args.base, args.out)
