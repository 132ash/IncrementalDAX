"""Align cold replay stalls with serial phases and check shared payload inodes."""
from importlib import import_module

from evaluation.workloads.runner.events import check
from .firstread import read

disk = import_module("improvements.standard-kvm.scripts.disk")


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
