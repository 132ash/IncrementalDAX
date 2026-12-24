"""Recalculate the headline comparisons using just the published tables."""
import csv
from collections import Counter
from math import isclose
from pathlib import Path
from statistics import geometric_mean

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.waves import split_task
from .audit import ORDER

TABLES = Path(__file__).resolve().parents[1] / "results/tables"


def table(name):
    with (TABLES / f"{name}.csv").open() as f:
        return list(csv.DictReader(f))


def totals(graphs):
    check([g["graph"] for g in graphs] == list(ORDER), "need five complete pairs")
    for arm in "AC":
        wall = sum(int(g[f"{arm}_elapsed_ns"]) for g in graphs)/1e9
        integral = sum(float(g[f"{arm}_gib_s"]) for g in graphs)
        peak = max(int(g[f"{arm}_peak_B"]) for g in graphs)
        names = [g["graph"] for g in graphs if int(g[f"{arm}_peak_B"]) == peak]
        yield arm, wall, integral, integral/wall, peak/2**30, ", ".join(names)


def summary():
    graphs = table("graphs")
    audit = table("correctness")
    check([(r["graph"], r["arm"]) for r in audit if r["status"] == "PASS" and r["wait"] == "zero"]
          == [(name, arm) for name, order in ORDER.items() for arm in order], "missing approved result")
    waves = table("waves")
    memory = table("memory")
    phases = {arm: Counter() for arm in "AC"}
    for graph in graphs:
        name = graph["graph"]
        for arm in "AC":
            seq = [w for w in waves if w["graph"] == name and w["arm"] == arm]
            end = int(seq[0]["begin_ns"])
            phases[arm]["pre"] += end
            for w in seq:
                check(end == int(w["begin_ns"]), "gap between waves")
                parts = split_task(w)
                parts.update({k: int(w[k+"_ns"]) for k in ("save", "exit", "tail")})
                phases[arm].update(parts)
                end += sum(parts.values())
                check(end == int(w["end_ns"]), "wrong wave total")
            check(end == int(graph[arm+"_elapsed_ns"]), "wrong wall time")
            integral = sum(float(b["gib_s"]) for b in memory if b["graph"] == name and b["arm"] == arm)
            check(isclose(integral, float(graph[arm+"_gib_s"]), abs_tol=5e-6), "wrong integral")
    print("arm  wall_s  GiB_s  avg_GiB  max_GiB  graph")
    for arm, wall, integral, avg, peak, name in totals(graphs):
        print(arm, f"{wall:.6f} {integral:.6f} {avg:.6f} {peak:.6f}", name)
    for key in ("seconds", "peak_gib", "gib_s", "avg_gib"):
        ratios = [float(g["C_"+key])/float(g["A_"+key]) for g in graphs]
        print(key, "geomean C/A", f"{geometric_mean(ratios):.6f}")
    print("phase  A_s  C_s  C_minus_A_s")
    for key, a in phases["A"].items():
        c = phases["C"][key]
        print(key, f"{a/1e9:.6f} {c/1e9:.6f} {(c-a)/1e9:+.6f}")


if __name__ == "__main__":
    summary()
