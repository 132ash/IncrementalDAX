"""Matched smoke test after the combined gate. No action uses other arms' feedback."""
from pathlib import Path
import sys

from . import parity as p

NAME = "combined-buffered"


def compare(root, baseline):
    p.validate_screen(root, NAME)
    def freeze():
        arms = p.config(root, baseline)
        arms["C"] = p.after.candidate(p.after.stock(root, baseline), NAME)
        return arms
    locks = freeze()
    p.check(locks["C"] == p.load(root / NAME / "lock.json"), "combined gate drift")
    with (root/"matched.json").open("xb") as log:
        log.write(p.run.canonical(locks))
    cells, graphs = {}, {}
    for arm, label in p.schedule(1):
        if arm not in cells:
            cells[arm] = p.prepare(root, "match-"+arm, arm, locks[arm])
        cell = cells[arm]
        p.stage(root, cell, label, "file-io", "time-"+label, "A" if arm == "A" else "C", label)
        row, result = p.audit(cell, arm, 1, label, locks[arm])
        p.check(graphs.setdefault(label, row["graph"]) == row["graph"], "different micro inputs")
        print(arm, label, *(round(row[k]/1e6, 3) for k in ("left_elapsed_ns", "right_elapsed_ns", "write_total_ns")),
              "save/fork", *(round(e.get("create_ns",e["elapsed_ns"])/1e6, 2)
                             for e in result["events"] if e["kind"] in ("SNAPSHOT","FORK")), flush=True)
        if label == p.cases(arm)[-1]:
            p.release(cell, arm)
    p.check(locks == freeze(), "matched input drift")


if __name__ == "__main__":
    compare(Path(sys.argv[1]), Path(sys.argv[2]))
