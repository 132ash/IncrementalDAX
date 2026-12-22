"""Recompute the last Ruff wave from stopped cells and optional diagnostic receipts.

All offsets are relative to the first s2 FORK. Bash readiness is reconstructed
from the event start and runtime duration. Only samples inside each window
count. Cgroup file changes include every backing and do not measure read I/O.
"""
import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path

RECEIPTS = "cb1f3a5717a39d6cd7dd59be5a22128dca7a07247e051d2a15a7baed6b7debbd"
RUFF = "05bb29888d5825eccbdfd511f844000529f9b7981de971f576e979fc3884b650"
PARENTS = ("trunk1", "trunk2", "trunk4", "trunk6")
REPLAY = Path("replay/ruff-bpo/C")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def process_ticks(first, last, services):
    """Match the monitor's endpoint CPU accounting by PID and process start tick."""
    hz = first["clock_ticks"]
    check(hz == last["clock_ticks"] and hz > 0 and not first["errors"] and not last["errors"],
          "incomplete CPU sample")
    roles = {services["server"]["pid"]: "server", services["uvm-ublk-daemon"]["pid"]: "daemon"}
    ticks = Counter()
    for key, now in last["processes"].items():
        if not now["in_cgroup"]:
            continue
        pid, birth = map(int, key.split(":"))
        old = first["processes"].get(key)
        if old is None and birth * 10**9 < first["monotonic_ns"] * hz:
            continue
        change = now["ticks"] - (old["ticks"] if old else 0)
        check(change >= 0, "process CPU counter reset")
        ticks[roles.get(pid, now["category"])] += change
    check({"server", "daemon"} <= ticks.keys(), "missing service process")
    return ticks


def summarize(samples, services):
    first, last = samples[0], samples[-1]
    duration = last["monotonic_ns"] - first["monotonic_ns"]
    a, b = first["cpu"], last["cpu"]
    usage = b["cgroup"]["usage_usec"] - a["cgroup"]["usage_usec"]
    throttled = b["cgroup"]["throttled_usec"] - a["cgroup"]["throttled_usec"]
    left, right = first["memory_stat"], last["memory_stat"]
    file_delta = right["file"] - left["file"]
    major = right["pgmajfault"] - left["pgmajfault"]
    check(duration > 0 and min(usage, throttled, major) >= 0, "invalid sampling interval")
    hz = a["clock_ticks"]
    row = dict(sample_ns=duration, file_before_B=left["file"], file_after_B=right["file"],
               net_file_B=file_delta, pgmajfault=major,
               net_file_KiB_per_major=round(file_delta / 1024 / major, 6) if major else None,
               cpu_us=usage, cpu_cores=round(usage * 1000 / duration, 6),
               throttled_us=throttled, clock_ticks=hz)
    ticks = process_ticks(a, b, services)
    for role in ("server", "daemon", "storage", "vmm"):
        row[role + "_ticks"] = ticks[role]
        row[role + "_cores"] = round(ticks[role] * 10**9 / hz / duration, 6)
    return row


def windows(folder, group, trial, checksums=None):
    def read(name):
        data = (folder / name).read_bytes()
        if checksums is not None:
            key = f"final-{group}-ruff-{trial}/{REPLAY}/{name}"
            check(sha256(data).hexdigest() == checksums[key], "changed Ruff receipt")
        return data

    result = json.loads(read("result.json"))
    check(result["status"] == "PASS" and result["service_cleanup"]["verified"]
          and result["variant"] == "C" and result["graph_id"] == RUFF and result["wait"] == "zero"
          and result["memory_limits"] == {"memory.max": str(61 << 29), "memory.swap.max": "0"}
          and result["monitor_profile"] == "light" and result["interval_seconds"] == 0.1,
          "expected a stopped zero-wait Ruff run with 30.5 GiB and light sampling")
    forks = [e for e in result["events"] if e["kind"] == "FORK"]
    calls = [e for e in result["lifecycle"] if e["operation"] == "fork"]
    handles = {e["sandbox_id"]: e for e in calls}
    check(len(forks) == len(calls) == len(handles) == 16, "incomplete Ruff restores")
    wave = forks[-4:]
    ready = []
    for parent, event in zip(PARENTS, wave):
        call = handles[event["sandbox_id"]]
        check(event["branch_id"] == parent + "-s2" and event["parent_branch_id"] == parent
              and event["snapshot_id"] == call["snapshot_id"]
              and 0 < call["executable_ready_ns"] <= event["elapsed_ns"], "wrong s2 branch or timing")
        ready.append(event["start_ns"] + call["executable_ready_ns"])
    start = min(e["start_ns"] for e in wave)
    origin = result["rollout_start_monotonic_ns"]
    first_tools = [min(e["start_ns"] for e in result["events"]
                       if e["kind"] == "TOOL" and e["branch_id"] == child["branch_id"]) for child in wave]
    series = read("monitor/host-timeseries.jsonl").splitlines()
    check(len(series) == result["host_monitor_samples"], "missing monitor samples")
    inside = []
    previous = 0
    for line in series:
        sample = json.loads(line)
        stamp = sample["monotonic_ns"]
        check(stamp > previous, "unordered monitor samples")
        previous = stamp
        if start <= stamp - origin <= max(ready):
            inside.append(sample)
    for label, end in (("first", min(ready)), ("last", max(ready))):
        samples = [s for s in inside if s["monotonic_ns"] - origin <= end]
        row = dict(group=group, round=trial, window=label, branches=len(wave),
                   ready_ns=end - start, samples=len(samples))
        if samples:
            row.update(sample_start_ns=samples[0]["monotonic_ns"] - origin - start,
                       sample_end_ns=samples[-1]["monotonic_ns"] - origin - start,
                       tools_started=sum(t <= samples[-1]["monotonic_ns"] - origin for t in first_tools))
        if len(samples) >= 2:
            row.update(summarize(samples, result["evidence"]["services"]))
        yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="original standard-after batch")
    parser.add_argument("output", type=Path, help="new wave.csv")
    parser.add_argument("--diagnostic", type=Path, help="one additional stopped cell or its Ruff C directory")
    args = parser.parse_args()
    records = (args.archive / "meta/receipts.sha256").read_bytes()
    check(sha256(records).hexdigest() == RECEIPTS, "unexpected archive index")
    checksums = {name: digest for digest, name in
                 (line.split("  ./", 1) for line in records.decode().splitlines() if "  ./" in line)}
    rows = []
    for trial in (1, 2, 3):
        for group in ("B", "O"):
            folder = args.archive / f"final-{group}-ruff-{trial}" / REPLAY
            rows.extend(windows(folder, group, trial, checksums))
    if args.diagnostic:
        cell = args.diagnostic
        folder = cell if (cell / "result.json").is_file() else cell / REPLAY
        rows.extend(windows(folder, "diagnostic", None))
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
