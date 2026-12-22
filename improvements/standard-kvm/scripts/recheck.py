"""Small, independent stock-host checks. No formal full-graph schedule here."""
from collections import defaultdict
from pathlib import Path
import sys

from . import after, evidence, report, run
from .verify import ORDERS, check, load, location


def jobs():
    for n in (1, 2, 3):
        for order in ORDERS:
            for arm in ("ON" if n % 2 else "NO"):
                yield arm, [f"check-{arm}-{order}-{n}", "O", order, n]


def screened(root, lock, name="selected"):
    cell = root / name
    check(load(cell / "lock.json") == lock and (cell / "verified.json").is_file()
          and not (cell / "runtime").exists() and not (cell / "prepared-caches").exists(), "missing screen")
    table = defaultdict(list)
    report.diagnostic_cell(cell, "off", lock, table)
    check(load(cell / "files/ept1/held.read")["bounds"]["complete"], "no alias or EOF test")
    for label in ("gate", "ept1"):
        after.readback(cell, cell / "files" / label, lock)
    check(all(not item["lost"] and not item["external_private"] for item in table["ioctls"]), "ioctl audit")
    for row in table["diagnostics"]:
        if row["order"] == "shuffle":
            check(not row["advice_target"] and not row["completed_pages"], "random speculation")
    return table


def waves(root, baseline):
    """Only the restore optimization can enter the independent Ruff diagnostic."""
    def config():
        return after.candidate(after.stock(root, baseline), "fast-restore")

    lock = config()
    screened(root, lock, "restore")
    evidence.nested(root, lock, defaultdict(list))
    for label, name in (("ruff-first", "restore-ruff"), ("first", "restore-first"), ("readers", "restore-readers")):
        note = load(root / (name + ".json"))
        job, prev = note["job"], note["lock"]
        check(job == [name, "O", label, 1] and
              {k:v for k,v in lock.items() if k != "scripts"} == {k:v for k,v in prev.items() if k != "scripts"},
              "different prefix")
        changed = {p for p in lock["scripts"].keys() | prev["scripts"].keys()
                   if lock["scripts"].get(p) != prev["scripts"].get(p)}
        check(changed <= {"improvements/standard-kvm/scripts/recheck.py"}, "different prefix scripts")
        local = defaultdict(list)
        report.unit(root, prev, local, job, 0)
        folder = location(root / name, label)
        after.readback(root / name, folder, prev)
        if label != "readers":
            evidence.selection(folder, local["restore"])
            check(any(w["fast_order_used"] for w in report.jsonlines(folder / "fork-timeline.jsonl")
                      if w["event"] == "child_restore_windows"), "optimization did not run")
    job = ["waves", "O", "ruff-bpo", 1]
    run.execute(root, [job], lambda _: lock, lambda: config() == lock, fork_trace=True)
    tables = defaultdict(list)
    report.unit(root, lock, tables, job, 0, fork_trace=True)
    after.readback(root / "waves", location(root / "waves", "ruff-bpo"), lock)
    print(tables["baseline"][0], flush=True)


def schedule(root, baseline, step):
    if step == "waves":
        return waves(root, baseline)
    check(step == "micro", "unknown check")

    def record():
        base = after.stock(root, baseline)
        return dict(O=after.candidate(base, "restore-both"),
                    N=after.candidate(base, "fast-fastlookup"),
                    jobs=[[arm, job] for arm, job in jobs()])

    frozen = record()
    path = root / "checks.json"
    screened(root, frozen["N"])
    if not path.exists():
        with path.open("xb") as out:
            out.write(run.canonical(frozen))
    check(frozen == load(path), "changed checks")
    previous = 0
    for arm, job in frozen["jobs"]:
        lock = frozen[arm]
        run.execute(root, [job], lambda _: lock, lambda: record() == frozen)
        local = defaultdict(list)
        previous = report.unit(root, lock, local, job, previous)
        after.readback(root / job[0], location(root / job[0], job[2]), lock)
        row = local["baseline"][0]
        print(job[0], {k: v for k, v in row.items() if k in (
            "elapsed_ns", "total_ns", "first_ns")}, flush=True)


if __name__ == "__main__":
    schedule(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
