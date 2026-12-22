"""Cold mapping screen only. Never extend the frozen B/O schedule."""
from collections import defaultdict
from pathlib import Path
import sys

from . import after, report, run
from .verify import check, diag, load, sha


def trial(root, baseline, name):
    check(name in ("file", "near"), "unknown cold mode")
    cell = root / name
    check((cell / "verified.json").is_file() and not (cell / "runtime").exists(), "missing screen")
    lock = load(cell / "lock.json")

    def unchanged():
        return lock == after.candidate(after.stock(root, baseline), name)

    check(unchanged(), "different candidate")
    report.diagnostic_cell(cell, "off", lock, defaultdict(list))
    run.execute(root, [[name + "-time", "O", "mmap", 1]], lambda _: lock, unchanged)


def file_window(row, pages, mode):
    """Measure overlap with the actual full scan. Do not infer completion of file advice."""
    observed, total, calls, elapsed = set(), 0, 0, 0
    for event in row["advice_trace"]["events"]:
        length = event.get("file_bytes", 0)
        if not length:
            continue
        check(mode in ("file", "near") and event["op"] == 6 and not event["skip"]
              and length == event["length"] and 8192 <= length <= 512*4096
              and length % 4096 == 0 and not event["failed"]
              and event["submitted"] == (min(65536, length) if mode == "near" else 0),
              "unexpected file advice")
        window = {(event["index"], event["generation"], event["offset"] + i)
                  for i in range(0, length, 4096)}
        if window & pages:
            observed.update(window)
            calls += 1
            total += length
            elapsed += event["file_ns"]
    return dict(file_calls=calls, file_requested_B=total, file_ns=elapsed,
                scan_pages=len(observed & pages), outside_scan=len(observed - pages),
                repeat_pages=total//4096-len(observed))


def export(original, root, out):
    base = load(original / "final.json")["O"]
    windows, costs, timings = [], [], []
    for name in ("long1", "file", "near"):
        cell = (original if name == "long1" else root) / name
        lock = load(cell / "lock.json")
        check(all(lock[k] == base[k] for k in ("boot", "fixture", "module", "parent", "order"))
              and lock["artifacts"]["kernel"] == base["artifacts"]["kernel"]
              and lock["candidate"] == ("both" if name == "long1" else name)
              and (lock["build"] == base["build"]) == (name == "long1"), "cold identity")
        t = defaultdict(list)
        report.diagnostic_cell(cell, "off", lock, t)
        folder = cell / "files/ept1"
        for label in ("gate", "ept1"):
            after.readback(cell, cell / "files" / label, lock)
        check(load(folder / "held.read")["bounds"]["complete"] and (cell / "verified.json").exists()
              and not (cell / "runtime").exists() and not (cell / "prepared-caches").exists(), "unfinished probe")
        result = load(folder / "result.json")
        _, _, pp = diag.writer_pages(folder, result, "refault")
        runs = len(load(folder / "actions.json")["info"]["writer"]["sources"]["tiny"])
        costs.append(dict(cell=name, build=lock["build"], runs=runs, gate_shared=t["gate"][0]["shared"],
                          cpu_us=result["host_total_cpu"]["usage_usec"], peak_B=result["memory_peak_bytes"],
                          read_B=result["io_delta"]["rbytes"], write_B=result["io_delta"]["wbytes"],
                          **{k: sum(r[k] for r in t["ioctls"]) for k in
                             ("vms", "external_private", "external_standard", "lost")}))
        for r in t["diagnostics"]:
            order, side, phase = r["order"], r["side"], r["phase"]
            h = load(folder / (order + ".read"))
            row = h[order + side + phase]
            windows.append(dict(cell=name, order=order, side=side, phase=phase, elapsed_ns=row["elapsed_ns"],
                                attempts=len(h["attempts"]), remaining=len(h["after"]),
                                **file_window(row, {p[2] for p in pp}, name),
                                **{k: r[k] for k in ("resident_before", "resident_after", "shared", "ept_pages",
                                    "advice_target", "completed_pages", "target_ns", "read_bytes", "file_read_B")}))
        timed = root / (name + "-time")
        if name != "long1" and timed.exists():
            report.unit(root, lock, t, [timed.name, "O", "mmap", 1], 0)
            f = timed / "files/mmap"
            after.readback(timed, f, lock)
            raw = load(f / "result.json")
            sample = t["baseline"][0]
            sample.update(group="cold", source_runs=len(load(f / "actions.json")["info"]["writer"]["sources"]["tiny"]))
            timings.append(dict(cell=name, **sample, cpu_us=raw["host_total_cpu"]["usage_usec"],
                                peak_B=raw["memory_peak_bytes"], read_B=raw["io_delta"]["rbytes"],
                                write_B=raw["io_delta"]["wbytes"], result_sha256=sha(f / "result.json")))
    check(costs[1]["build"] == costs[2]["build"], "different treatment builds")
    out.mkdir()
    for name, rows in (("windows", windows), ("costs", costs), ("timings", timings)):
        report.dump(out / (name + ".csv"), rows)


if __name__ == "__main__":
    if sys.argv[1] == "sample":
        trial(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
    elif sys.argv[1] == "export":
        export(*map(Path, sys.argv[2:]))
    else:
        raise SystemExit("expected sample or export")
