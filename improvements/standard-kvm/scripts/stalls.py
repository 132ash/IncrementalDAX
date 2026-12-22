"""Diagnostic sampler for the cold parent only. Never run on cost cells."""
from collections import Counter
import json
from pathlib import Path
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from . import parity as p


def tasks(cell, folder):
    records = (folder / "host-source.jsonl").read_text().splitlines()
    if not records:
        return
    try:
        ready = json.loads(records[0])
    except json.JSONDecodeError:
        return
    if not ready["cold"] or ready["stage"] != "ready":
        return
    proc = Path("/proc", str(ready["pid"]))
    work = (proc / "cwd").resolve(strict=True)
    if not work.is_relative_to(cell / "runtime") or (proc/"comm").read_text().strip() != "firecracker":
        return
    vcpus = []
    for thread in (proc / "task").iterdir():
        if "vcpu" not in (thread/"comm").read_text().lower():
            continue
        data = (thread / "stat").read_text().rsplit(")", 1)[-1].split()
        vcpus.append(dict(faults=int(data[9]), ticks=int(data[11])+int(data[12]),
                          wchan=(thread / "wchan").read_text().strip(), state=data[0]))
    if len(vcpus) == 2:
        return dict(ns=time.monotonic_ns(), cores=vcpus)


def summary(folder, data):
    result = p.load(folder / "result.json")
    events = result["events"]
    origin = result["rollout_start_monotonic_ns"]
    save = next(e for e in events if e["kind"] == "SNAPSHOT")
    retire = next(e for e in events if e["kind"] == "RETIRE")
    rows = [r for r in data if save["end_ns"] < r["ns"] - origin < retire["start_ns"]]
    summary = dict(gap_ns=retire["start_ns"] - save["end_ns"], samples=len(rows),
                   channels=Counter(c["wchan"] for r in rows for c in r["cores"]))
    if len(rows) > 1:
        for key in ("faults", "ticks"):
            summary[key] = sum(c[key] for c in rows[-1]["cores"]) - sum(c[key] for c in rows[0]["cores"])
        summary["span_ns"] = rows[-1]["ns"] - rows[0]["ns"]
    return summary


def profile(root, baseline, choice, name):
    lock = p.after.candidate(p.after.stock(root, baseline), choice)
    cell = p.prepare(root, name, "C", lock)
    (cell/"lock.json").write_bytes(p.run.canonical(lock))
    folder = cell / "files/write"
    data = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(p.stage, root, cell, "write", "file-io", "time-write", "C", "write")
        while not job.done():
            try:
                row = tasks(cell, folder)
                if row:
                    data.append(row)
                elif data:
                    break
            except (FileNotFoundError, ProcessLookupError):
                if data:
                    break
            # Only the sampling process yields. No delay or extra work in the guest.
            time.sleep(.015)
        job.result()
    (cell / "stall.json").write_bytes(p.run.canonical(data))
    p.audit(cell, "C", 0, "write", lock)
    p.release(cell, "C")
    print(name, summary(folder, data))


if __name__ == "__main__":
    profile(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:])
