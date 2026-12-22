"""Independent observation of the two cold vCPUs. No guest command or extra I/O."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

from ..scripts import parity as p


def parent(result):
    start, save, retire = result["events"][:3]
    p.check([(e["kind"], e["branch_id"]) for e in (start, save, retire)] ==
            [("START", "base"), ("SNAPSHOT", "base"), ("RETIRE", "base")], "wrong parent")
    vm, = [v for v in result["evidence"]["vms"] if v["sandbox_id"] == start["sandbox_id"]]
    lower, = [r for r in vm["root_sources"] if r["role"] == "lower"]
    cap = save["dax"]["capture"]
    base, = [b for b in cap["bindings"] if b["binding"] == 0]
    p.check(vm["cold"] and base["identity"] == cap["guest_root"]["base_identity"]
            == [lower["device"], lower["inode"]] and base["kind"] == base["offset"] == base["slot"] == 0
            and base["generation"] == 1 and cap["stages"]["prepare_source_calls"] == 1, "base mismatch")
    return save, retire, lower, cap


def complete(raw):
    count, written = map(int, re.search(r"entries-in-buffer/entries-written:\s*(\d+)/(\d+)", raw).groups())
    events = [line for line in raw.splitlines() if line and not line.startswith("#")]
    p.check(count == written == len(events) and count, "incomplete trace")
    return events


def flow(events, fd, first, last, samples):
    opened, tap = {}, []
    for line in events:
        m = re.search(r"-(\d+)\s+\[.*?\]\s+\S+\s+([0-9.]+): sys_(readv|writev)(\(| -> )(.*)", line)
        p.check(m, "unknown vector I/O format")
        tid, ts, op, phase, args = m.groups()
        if phase == "(":
            opened[tid] = int(re.search(r"fd: (0x\w+)", args)[1], 16)
        elif opened.pop(tid, None) == fd and 0 < int(args, 0) < 100000:
            now = int(Decimal(ts) * 10**9)
            if first < now < last:
                tap.append([op, now - first])
    p.check(tap and len(samples) > 2, "missing TAP or scheduling coverage")
    start, stop = samples[0], samples[-1]
    delta = [sum(c[i] for c in stop[1]) - sum(c[i] for c in start[1]) for i in (0, 1)]
    p.check(min(delta) >= 0, "scheduler counter reset")
    return dict(events=len(events), lost=0, gap_ns=last-first, tap=tap, samples=len(samples),
                cpu_ns=delta[0], queue_ns=delta[1], span_ns=stop[0]-start[0])


def summarize(result, data, raw, fd=None):
    save, retire, lower, _ = parent(result)
    origin = result["rollout_start_monotonic_ns"]
    first, last = origin + save["end_ns"], origin + retire["start_ns"]
    samples = [(ns, r) for ns, r in data if first < ns < last]
    rows = [r for _, r in samples]
    p.check(len(rows) >= 2 and all(len(r) == 2 for r in rows), "vCPU coverage")
    events = complete(raw)
    if fd is not None:
        return flow(events, fd, first, last, samples)
    faults = sum(b[2] - a[2] for a, b in zip(rows[0], rows[-1], strict=True))
    points, new_pages, other = [], 0, 0
    device = os.major(lower["device"]), os.minor(lower["device"])
    for line in events:
        m = re.search(r"([0-9.]+): mm_filemap_(fault|add_to_page_cache): dev[= ](\d+):(\d+) ino[= ](\w+)", line)
        p.check(m, "unknown filemap trace format")
        ts, event, major, minor, inode = m.groups()
        if not first < int(Decimal(ts) * 10**9) < last:
            continue
        if (int(major), int(minor)) != device or int(inode, 16) != lower["inode"]:
            other += 1
        elif event == "fault":
            points.append(int(re.search(r"ofs=(\d+)", line)[1]))
        else:
            new_pages += 1 << int(re.search(r"order=(\d+)", line)[1])
    return dict(gap_ns=last-first, samples=len(rows), vcpu_major=faults,
                folio_stacks=sum("folio_wait_bit_common" in c[4] for pair in rows for c in pair),
                events=len(events), lost=0, lower_faults=len(points),
                unique=len(set(points)), lower_insertions=new_pages, other=other)


def threads(cell, folder):
    row = next(iter(p.report.jsonlines(folder / "host-source.jsonl")))
    proc = Path("/proc", str(row["pid"]))
    p.check(row["cold"] and row["stage"] == "ready" and (proc / "comm").read_text().strip() == "firecracker"
            and (proc / "cwd").resolve(strict=True).is_relative_to(cell / "runtime"), "unowned VMM")
    tasks = [t for t in (proc / "task").iterdir() if "vcpu" in (t / "comm").read_text()]
    p.check(len(tasks) == 2, "unexpected vCPU count")
    return proc, tasks


def sample(tasks, network):
    row = []
    for task in tasks:
        if network:
            row.append([int(t) for t in (task / "schedstat").read_text().split()[:2]])
            continue
        stat = (task / "stat").read_text().rsplit(")", 1)[-1].split()
        chan = (task / "wchan").read_text().strip()
        stack = re.findall(r"\] (\w+)\+", (task / "stack").read_text()) if stat[0] == "D" else []
        row.append([stat[0], chan, int(stat[9]), int(stat[11])+int(stat[12]), stack])
    return time.monotonic_ns(), row


def observe(root, cell, lock, label, network):
    folder = cell / "files" / label
    trace = Path("/sys/kernel/tracing/instances") / ("wait-" + uuid4().hex)
    trace.mkdir()
    data, tasks, fd = [], [], None
    try:
        (trace / "tracing_on").write_text("0")
        (trace / "buffer_size_kb").write_text("1024")
        (trace / "trace_clock").write_text("mono")
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(p.stage, root, cell, label, "file-io", "time-" + label, "C", label)
            while not job.done():
                try:
                    if not tasks:
                        proc, tasks = threads(cell, folder)
                        threads_to_watch = tasks
                        names = ["filemap/mm_filemap_fault", "filemap/mm_filemap_add_to_page_cache"]
                        if network:
                            fd, = [int(t.name) for t in (proc / "fd").iterdir()
                                   if os.readlink(t) == "/dev/net/tun"]
                            threads_to_watch = list((proc / "task").iterdir())
                            names = [f"syscalls/sys_{phase}_{op}" for op in ("readv", "writev")
                                     for phase in ("enter", "exit")]
                        (trace / "set_event_pid").write_text(" ".join(t.name for t in threads_to_watch))
                        for name in names:
                            (trace / "events" / name / "enable").write_text("1")
                        (trace / "tracing_on").write_text("1")
                    data.append(sample(tasks, network))
                except (FileNotFoundError, ProcessLookupError, StopIteration, json.JSONDecodeError):
                    if tasks:
                        break
                # Only the observer yields. No change to the replay or guest.
                time.sleep(.001 if network else .005)
            (trace / "tracing_on").write_text("0")
            raw = (trace / "trace").read_text()
            job.result()
    finally:
        (trace / "tracing_on").write_text("0")
        (trace / "events/enable").write_text("0")
        trace.rmdir()
    _, result = p.audit(cell, "C", 0, label, lock)
    dest = folder / ("flow.json" if network else "wait.json")
    dest.write_bytes(p.run.canonical(summarize(result, data, raw, fd)))


def run(root, baseline, name, variant, kind="files"):
    p.check(variant in ("slim", "handoff") and kind in ("files", "flow"), "unknown control")
    lock = p.after.candidate(p.after.stock(root, baseline), variant + "-buffered")
    cell = p.prepare(root, name, "C", lock)
    (cell / "lock.json").write_bytes(p.run.canonical(lock))
    try:
        for label in (("pread", "write") if kind == "flow" else ("pread", "random", "shuffle")):
            observe(root, cell, lock, label, kind == "flow")
    finally:
        p.release(cell, "C")


if __name__ == "__main__":
    run(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:])
