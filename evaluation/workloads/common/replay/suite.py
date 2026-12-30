"""Run or recompute a frozen batch according to its registered replay schedule."""
import argparse
from collections import defaultdict
from pathlib import Path

from evaluation.workloads.common.sampling.rollout import FORK_SCOPES
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.common.graphs.suffix import leaves
from evaluation.workloads.common.replay import cost
from evaluation.checkpoint.rollout import pages
from evaluation.workloads.common.replay.receipts import serial


def observations(name, report, tables):
    tables["sharing"].extend(dict(graph=name, **row) for row in pages.table(report))
    for variant, run in report["runs"].items():
        tags = dict(graph=name, digest=report["graph"], variant=variant)
        tables["diagnostics"].append(dict(**tags, build=report["build"],
                                         **{k: v for k, v in run.items() if k not in ("cuts", "operations")}))
        for cut, data in run["cuts"].items():
            tables["versions"].append(dict(**tags, cut=cut, **{k: v for k, v in data.items() if k != "clear"},
                                           **{"clear_" + k: v for k, v in data["clear"].items()}))
        for branch, groups in run["operations"].items():
            row = dict(**tags, branch=branch, changed=groups["changed"])
            for field in ("demand", "writes", "paths", "clear_status"):
                row.update({field + "_" + k: v for k, v in groups[field].items()})
            tables["operations"].append(row)


def effects(rows):
    """Never average the two S arms or subtract peaks to estimate sharing."""
    groups = defaultdict(dict)
    for r in rows:
        key = r["graph"], r["round"]
        group = groups[key]
        check(r["variant"] not in group and r["position"] == len(group)+1, "duplicate or reordered variant")
        group[r["variant"]] = r
    for (graph, rnd), group in groups.items():
        check("".join(group) == cost.ORDER[rnd], "missing or mismatched timing arm")
        indexed = group["I"]
        for base in ("S", "D"):
            row = dict(graph=graph, digest=indexed["digest"], round=rnd, baseline=base, solo=indexed["solo"])
            for key in ("seconds", "peak_gib", "avg_gib", "gib_s", "concurrent_avg_gib", "concurrent_gib_s",
                        "first_p95_ms", "tool_p95_ms", "ram_mib", "checkpoint_sum_ms",
                        "suffix_s", "suffix_gib_s", "suffix_avg_gib"):
                b, i = group[base].get(key), indexed.get(key)
                row[key + "_pct"] = (i / b - 1) * 100 if b and i is not None else None
            yield row


def plan(base, *, scope=None):
    """Check the entire inventory before preparation or the first timed group."""
    sources = approved(base) if scope is None else approved(base, scope=scope)
    status = {}
    shared = None
    for source in sources:
        graph = read_graph(source)
        check(graph.get("scope") not in FORK_SCOPES, "engineering graphs cannot enter system comparisons")
        current = cost.shared(graph)
        check(shared is None or shared == current, "mixed replay schedules")
        shared = current
        status[source] = dict(graph=source.stem, digest=graph["digest"], solo_paths=0 if shared else len(leaves(graph)),
                              diagnostics="excluded" if shared else "pending", timing="pending")
    check(status, "empty replay inventory")
    return status, shared


def suite(base, output, *, run=False):
    status, shared = plan(base)
    tables, backing = defaultdict(list), {}
    rounds = list(cost.SHARED_ROUNDS if shared else cost.ORDER)
    expected = [(rnd, variant) for rnd in rounds for variant in cost.ORDER[rnd]]
    manifest = cost.read(base / "manifest.json")
    output.mkdir(mode=0o700)
    try:
        if not shared:
            for source in status:
                status[source]["diagnostics"] = "incomplete"
                batches = [base / f"{source.stem}-diag-{v}" for v in pages.ARMS]
                result = pages.report(source, batches, manifest, run=run)
                check(result["graph"] == status[source]["digest"], "diagnostic graph changed")
                for row in result["runs"].values():
                    task = source.stem.split("-")[0]
                    check(backing.setdefault(task, row["backing"]) == row["backing"], "changed task backing")
                observations(source.stem, result, tables)
                serial(tables["diagnostics"])
                status[source]["diagnostics"] = "verified"
        for source in status:
            status[source]["timing"] = "incomplete"
            runs, cuts = cost.matrix(base, source, rounds, run=run, solo=not shared)
            task = source.stem.split("-")[0]
            digest = status[source]["digest"]
            check(len(runs) == len(expected) * (1 + status[source]["solo_paths"])
                  and [(r["round"], r["variant"]) for r in runs if not r["solo"]] == expected
                  and all(row["source"] == digest and row["build"] == manifest["build_id"]
                          and (row["solo"] or (row["graph"] == source.stem and row["digest"] == digest))
                          and row["backing"] == backing.setdefault(task, row["backing"]) for row in runs),
                  "incomplete timing or changed graph, build or backing")
            serial(tables.get("diagnostics", []) + tables["cost"] + runs)
            tables["effects"].extend(effects(runs))
            tables["cost"].extend(runs)
            tables["saves"].extend(cuts)
            status[source]["timing"] = "verified"
    finally:
        # An exception stops the sweep. Keep every input in the denominator
        # and leave the failed cell's original receipt in its own directory.
        dump(output / "status.csv", list(status.values()))
        for name, rows in tables.items():
            dump(output / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("mode", choices=("run", "report"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    suite(args.base.resolve(strict=True), args.output, run=args.mode == "run")
