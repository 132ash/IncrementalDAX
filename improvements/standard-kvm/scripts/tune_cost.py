"""Zero-wait file costs. Freeze the schedule before preparing any new service."""
from pathlib import Path
import sys

from . import parity as p


def costs(root, baseline, sequence, arms, labels):
    p.check(sequence.isalnum() and labels and len(set(labels)) == len(labels)
            and set(labels) <= set(p.CASES) and len(arms) == len(set(arms)), "cost selection")

    def freeze():
        original = p.after.stock(root, baseline)
        return {key: p.config(root, baseline)["A"] if key == "A" else p.after.candidate(original, key)
                for key in arms}

    locks = freeze()
    for key in arms:
        if key not in ("A", "combined-buffered"):
            p.validate_screen(root, key)
            gate = p.load(root / key / "lock.json")
            p.check(all(gate[k] == v for k, v in locks[key].items() if k != "scripts"), "gate drift")
    with (root / (sequence + ".json")).open("xb") as f:
        f.write(p.run.canonical(dict(arms=arms, labels=labels, locks=locks)))
    cells, graphs = {}, {}
    for label in labels:
        for index, key in enumerate(arms):
            arm = "A" if key == "A" else "C"
            if key not in cells:
                cell = p.prepare(root, f"{sequence}-{index}", arm, locks[key])
                (cell / "lock.json").write_bytes(p.run.canonical(locks[key]))
                cells[key] = cell
            cell = cells[key]
            p.stage(root, cell, label, "file-io", "time-" + label, arm, label)
            row, result = p.audit(cell, arm, 1, label, locks[key])
            p.check(graphs.setdefault(label, row["graph"]) == row["graph"], "different inputs")
            es = result["events"]
            print(key, label, "read/write", *(round(row[x]/1e6, 2) for x in (
                      "left_elapsed_ns", "right_elapsed_ns", "write_total_ns")),
                  "C/R", *(round(e.get("create_ns", e["elapsed_ns"])/1e6, 2)
                           for e in es if e["kind"] in ("FORK", "SNAPSHOT")),
                  "start/gap/wall", round(es[0]["elapsed_ns"]/1e6),
                  round((es[2]["start_ns"]-es[1]["end_ns"])/1e6), round(result["elapsed_ns"]/1e6),
                  flush=True)
            if label == labels[-1]:
                p.release(cell, arm)
    p.check(locks == freeze(), "inputs changed")


if __name__ == "__main__":
    costs(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4].split(","), sys.argv[5:] or list(p.CASES))
