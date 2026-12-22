"""Revalidate the stopped K, B and O receipts and apply the seven predeclared gates."""
from collections import defaultdict
from pathlib import Path
from statistics import median
import sys

from . import after, evidence, report
from .verify import ORDERS, GRAPHS_K, check, load, location, schedule as baseline_jobs, sha

GUARDS = ("first_wave_ms", "first_p95_ms", "save_median_ns", "cpu_us", "read_B", "write_B", "peak_B", "gib_s")


def compare(rows):
    samples = defaultdict(dict)
    for row in rows:
        if row["group"] in ("K", "B", "O"):
            key = row["group"], row["task"]
            check(row["round"] not in samples[key], "duplicate observation")
            samples[key][row["round"]] = row
    for task in (*ORDERS, *GRAPHS_K):
        primary = ("elapsed_ns",) if task in ORDERS else ("wall_ns", "fork_median_ns")
        guards = ("total_ns",) if task in ORDERS else GUARDS
        for field in (*primary, *guards):
            values = {}
            for group in "KBO":
                triplet = samples[group, task]
                check(set(triplet) == {1, 2, 3}, "missing round")
                values[group] = [triplet[n][field] for n in range(1, 4)]
            k, b, o = [median(values[g]) for g in "KBO"]
            limit = 100 if field in primary else 105
            result = dict(task=task, metric=field, primary=field in primary, limit_pct=limit,
                          K=k, B=b, O=o, B_K=b/k if k else None, O_K=o/k if k else None,
                          B_minus_K=b-k, O_minus_K=o-k, O_minus_B=o-b,
                          recovered=(b-o)/(b-k) if b>k else None,
                          B_pass=b*100 <= k*limit, O_pass=o*100 <= k*limit)
            for group, row in values.items():
                result[group+"_min"], result[group+"_max"] = min(row), max(row)
            for i, (bi, oi) in enumerate(zip(values["B"], values["O"], strict=True), start=1):
                result[f"O_B_{i}"] = oi/bi if bi else None
            yield result


def read_jobs():
    for n in (1, 2, 3):
        for order in ORDERS:
            for arm in ("ON" if n % 2 else "NO"):
                yield arm, [f"check-{arm}-{order}-{n}", "O", order, n]


def comparisons(rows):
    for task in ORDERS:
        for field, limit in (("elapsed_ns", 100), ("total_ns", 105)):
            points = {}
            for arm in "KON":
                raw = [r for r in rows if r["task"] == task and r["group"] == arm]
                check([r["round"] for r in raw] == [1, 2, 3], "missing round")
                points[arm] = [r[field] for r in raw]
            k, o, n = [median(points[g]) for g in "KON"]
            item = dict(task=task, metric=field, K=k, O=o, N=n, N_K=n/k, N_O=n/o,
                        limit_pct=limit, K_ok=n*100 <= limit*k, O_ok=n*100 <= limit*o)
            for arm, v in points.items():
                item[arm+"_min"], item[arm+"_max"] = min(v), max(v)
            for i in range(3):
                item["N_O_"+str(i+1)] = points["N"][i]/points["O"][i]
            yield item


def export(root, baseline, out):
    initial, final = (load(root / (s+".json")) for s in ("initial", "final"))
    k = load(baseline / "lock-zero.json")
    check(sha(baseline / "lock-zero.json") == "7615eb474903dc07884159c82c7b11b8a151a58a35a3c0b675beec6a77a9f761",
          "K lock")
    check(initial["B"]["boot"] == final["B"]["boot"] == final["O"]["boot"] == load(root / "host.json")["boot"]
          != k["boot"] and initial["B"]["build"] == final["B"]["build"] == k["build"] == final["O"]["parent"],
          "different host or build")
    tables, old = defaultdict(list), defaultdict(list)
    previous = 0
    for job in baseline_jobs():
        previous = report.unit(baseline, k, old, job, previous)
    previous = 0
    for stage, data in (("initial", initial), ("final", final)):
        check(data["jobs"] == list(after.schedule(stage)), "order drift")
        for job in data["jobs"]:
            name, group, label, n = job
            lock = data[group]
            previous = report.unit(root, lock, tables, job, previous)
            row = tables["baseline"][-1]
            if label in ORDERS:
                actions = load(location(root / name, label) / "actions.json")["info"]
                row["source_runs"] = len(actions["writer"]["sources"]["tiny"])
            after.readback(root / name, location(root / name, label), lock)
            if group == "O":
                evidence.advice(tables, location(root / name, label), name)
        if stage == "initial":
            for key in ("costs", "baseline", "forks"):
                for entry in tables[key]:
                    entry["group"] = "B-initial"
    evidence.screens(root, tables)
    evidence.prefixes(root, tables)
    evidence.nested(root, final["O"], tables)
    tables["comparison"] = list(compare(old["baseline"] + tables["baseline"]))
    check(sum(r["primary"] for r in tables["comparison"]) == 7 and len(tables["comparison"]) == 26,
          "metric coverage")
    out.mkdir()
    for key, rows in tables.items():
        if rows:
            report.dump(out / (key + ".csv"), rows)
    print({key: len(rows) for key, rows in tables.items()})


if __name__ == "__main__":
    export(*map(Path, sys.argv[1:]))
