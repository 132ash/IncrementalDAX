"""Independent block diagnosis. Retain durations only, never sector numbers or task names."""
from collections import Counter
from pathlib import Path
import os
import re
import sys
from uuid import uuid4

from ..scripts import parity as p

# Stock host LVM backing disk. Refuse a changed mapping instead of observing an unrelated disk.
DISK = (8, 16)


def trace_rows(raw, origin):
    head = re.search(r"entries-in-buffer/entries-written:\s*(\d+)/(\d+)", raw)
    lines = [line for line in raw.splitlines() if line.strip() and not line.startswith("#")]
    p.check(head and int(head[1]) == int(head[2]) == len(lines) and lines, "lost disk events")
    pending, active, data = {}, {}, []
    misses = Counter()
    for line in lines:
        m = re.search(r"(\d+\.\d+): block_rq_(insert|issue|complete): 8,16 (\w+) .*?\) (\d+) \+ (\d+)", line)
        p.check(m, "unexpected block trace")
        stamp, op, flags, off, sectors = m.groups()
        now = (int(float(stamp) * 1e9) - origin) / 1e6
        key = flags[0], off, sectors
        if op == "insert":
            pending[key] = now
        elif op == "issue":
            if key in active:
                misses["repeated_issue"] += 1
            if key not in pending:
                misses["missing_insert"] += 1
            active[key] = now, now - pending.pop(key, now)
        elif key in active:
            start, wait = active.pop(key)
            data.append([start, flags[0], int(sectors) * 512, wait, now - start])
        else:
            misses["no_issue"] += 1
    misses["unfinished"] = len(active)
    return [head[0], dict(misses), data]


def diagnose(root, baseline, key, name, *labels):
    dev = root.stat().st_dev
    blk = Path("/sys/dev/block") / f"{os.major(dev)}:{os.minor(dev)}"
    p.check((blk / "slaves/sdb3").exists() and Path("/sys/block/sdb/dev").read_text().strip() == "8:16",
            "stock LVM device changed")
    p.check(labels and set(labels) <= set(p.CASES) and len(set(labels)) == len(labels), "bad disk selection")
    lock = p.after.candidate(p.after.stock(root, baseline), key)
    cell = p.prepare(root, name, "C", lock)
    try:
        (cell / "lock.json").write_bytes(p.run.canonical(lock))
        for label in labels:
            trace = Path("/sys/kernel/tracing/instances") / ("life-" + uuid4().hex)
            trace.mkdir()
            try:
                (trace / "tracing_on").write_text("0")
                (trace / "trace_clock").write_text("mono")
                (trace / "buffer_size_kb").write_text("2048")
                for op in ("insert", "issue", "complete"):
                    event = trace / "events/block" / ("block_rq_" + op)
                    (event / "filter").write_text(f"dev == {(DISK[0] << 20) + DISK[1]}")
                    (event / "enable").write_text("1")
                (trace / "tracing_on").write_text("1")
                p.stage(root, cell, label, "file-io", "time-" + label, "C", label)
                (trace / "tracing_on").write_text("0")
                raw = (trace / "trace").read_text()
            finally:
                trace.rmdir()
            _, result = p.audit(cell, "C", 0, label, lock)
            rows = trace_rows(raw, result["rollout_start_monotonic_ns"])
            (cell / "files" / label / "disk.json").write_bytes(p.run.canonical(rows))
            print(name, label, rows[:2], result["events"][0]["elapsed_ns"])
    finally:
        p.release(cell, "C")


if __name__ == "__main__":
    diagnose(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:])
