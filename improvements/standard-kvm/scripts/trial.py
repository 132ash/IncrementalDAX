"""Single-round attribution only. Run each arm after its own diagnostic gate."""
from pathlib import Path
import sys

from . import parity as p

CASES = {
    "sparse": ("pread", "shuffle"),
    "sparse-buffered": ("pread", "shuffle", "write"),
    "ahead": ("pread", "mmap", "shuffle", "write", "random"),
    "report": ("pread", "shuffle", "write"),
}


def single(root, baseline, key):
    p.validate_screen(root, key)

    def lock():
        return p.after.candidate(p.after.stock(root, baseline), key)

    before = lock()
    screen = p.load(root / key / "lock.json")
    p.check({k:v for k,v in before.items() if k != "scripts"} ==
            {k:v for k,v in screen.items() if k != "scripts"}, "gate installation")
    cell = p.prepare(root, "trial-" + key, key, before)
    (cell / "lock.json").write_bytes(p.run.canonical(before))
    for label in CASES[key]:
        p.stage(root, cell, label, "file-io", "time-" + label, "C", label)
        row, result = p.audit(cell, key, 1, label, before)
        saves = [e for e in result["events"] if e["kind"] == "SNAPSHOT"]
        inc = saves[-1]
        print(key, label, *(round(row[k]/1e6, 3) for k in ("left_elapsed_ns", "right_elapsed_ns", "write_total_ns")),
              "save/fork", *(round(e.get("create_ns", e["elapsed_ns"])/1e6, 2)
                               for e in result["events"] if e["kind"] in ("SNAPSHOT","FORK")),
              "scan/report", round(inc["timing"]["ram_scan_ns"]/1e6, 3),
              round(inc["dax"]["capture"]["stages"]["report_free_ns"]/1e6, 3), flush=True)
    p.release(cell, key)
    p.check(before == lock(), "trial drift")


if __name__ == "__main__":
    for key in sys.argv[3:]:
        single(Path(sys.argv[1]), Path(sys.argv[2]), key)
