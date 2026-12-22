"""Audit the old cost runs and separate diagnostic receipts. Export aggregate data only."""
from importlib import import_module
from pathlib import Path
import sys

from evaluation.workloads.runner.metrics import dump
from . import boot, ept

p = import_module("improvements.standard-kvm.scripts.parity")
check, load = p.check, p.load
CASES = ("write", "random")


def costs(tune, locks):
    rows = []
    for n, key in enumerate(("A", "combined-buffered", "tuned-buffered")):
        cell = tune / f"final-{n}"
        check(load(cell / "lock.json") == locks[key], "timing configuration")
        for case in CASES:
            timing, result = p.audit(cell, "A" if n == 0 else "C", 0, case, locks[key])
            writer = load(cell / "files" / case / "actions.json")["info"]["writer"]["write"]
            row = dict(arm=key, case=case, graph=timing["graph"], result=timing["result"])
            for k in ("calls", "bytes", "minor", "major", "open_ns", "io_ns", "fsync_ns",
                      "close_ns", "total_ns"):
                row[k] = writer[k]
            if n:
                snap, = [e for e in result["events"]
                         if e["kind"] == "SNAPSHOT" and e["branch_id"] == "writer"]
                capture = snap["dax"]["capture"]
                for k in ("freeze_start", "freeze_end", "handoff_ns", "installed_pages",
                          "incremental_installed_pages", "payload_copy_bytes"):
                    row[k] = capture[k]
                for k in ("freeze_ns", "ranges_vsock_ns", "ranges_ioctl_ns", "guest_handoff_ioctl_ns"):
                    row[k] = capture["stages"][k]
            rows.append(row)
    for case in CASES:
        check(len({r["graph"] for r in rows if r["case"] == case}) == 1, "timing graph")
    return rows


def functions(writer, case):
    check(writer["kept"] == writer["written"] > 0, "lost trace records")
    calls = writer["functions"]
    check(calls["vfs_write"][0] == writer["calls"] == calls["generic_perform_write"][0]
          and calls["ext4_sync_file"][0] == 1, "missing top-level calls")
    for func, (count, us, available) in sorted(calls.items()):
        check(available or count == us == 0, "unavailable probe")
        yield dict(case=case, function=func, available=available, calls=count, inclusive_us=us)


def diagnostics(root, locks):
    rows, fg = [], []
    for name in ("A", "C", "FG"):
        cell = root / name
        arm = "A" if name == "A" else "C"
        lock = locks["A" if arm == "A" else "tuned-buffered"]
        check(load(cell / "lock.json") == lock, "diagnostic configuration")
        digest = p.sha(root / "lock" / ("graph" if name == "FG" else "split"))
        for case in CASES:
            timing, result = p.audit(cell, arm, 0, case, dict(lock, fixture=digest))
            writer = load(cell / "files" / case / "actions.json")["info"]["writer"]["write"]
            check(writer == load(cell / "files" / case / "timing.json")["writer"]["write"],
                  "different writer receipts")
            rows.append(dict(arm=name, case=case, build=result["build_id"], fixture=digest,
                             graph=timing["graph"], result=timing["result"], minor=writer["minor"],
                             major=writer["major"], io_ns=writer["io_ns"], fsync_ns=writer["fsync_ns"],
                             request_ns=result["lifecycle"][0]["start_request_ns"],
                             records=writer.get("kept")))
            if name == "FG":
                fg.extend(functions(writer, case))
    for case in CASES:
        check(len({r["graph"] for r in rows if r["case"] == case and r["arm"] != "FG"}) == 1,
              "A/C diagnostic graph")
    return rows, fg


def main(root, tune, output):
    locks = load(tune / "final.json")["locks"]
    samples, fg = diagnostics(root, locks)
    tables = dict(costs=costs(tune, locks), samples=samples, functions=fg,
                  ept=ept.rows(root), boot=boot.rows(root))
    output.mkdir()
    for name, data in tables.items():
        dump(output / (name + ".csv"), data)
        print(name, len(data))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
