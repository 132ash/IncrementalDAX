"""Compare the historical Maven TVCache graph after verifying the full frozen batch.

Prepare a separate system batch with `evaluation/run.sh e2e "$D" prepare maven`.
Use the e2e CPU/NUMA binding for run. Report only reads existing receipts.
"""
import argparse
from collections import defaultdict
import os
from pathlib import Path

from evaluation.checkpoint.rollout import pages
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.common.graphs.tvcache_shape import measure
from evaluation.workloads.common.replay import cost, suite
from evaluation.workloads.common.replay.receipts import serial
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.run import API_KEYS, read_graph


def compare(base, output, *, run=False):
    check(not any(os.environ.get(key) for key in (*API_KEYS, "CODEX_HOME")),
          "remove model credentials before replay")
    repo = Path(__file__).resolve().parents[4]
    for path in (base, output):
        check(path == path.resolve() and path != Path("/") and not path.is_relative_to(repo),
              "use absolute private paths outside the repository without symlinks")
    sources = approved(base, scope="maven")
    source, = [p for p in sources if p.stem == "maven-rollout-tvcache"]
    graph = read_graph(source)
    check(not cost.shared(graph), "shared batches require e2e run or report for all three graphs")
    if run:
        check(measure(graph["waves"], task="maven")["meets_target"],
              "Maven TVCache needs both early and late forks before comparison")
    manifest = cost.read(base / "manifest.json")
    # Keep all three digests in the receipt. No other graphs or solos are scheduled.
    status = [dict(graph=p.stem, digest=read_graph(p)["digest"], selected=int(p == source),
                   diagnostics="pending" if p == source else "excluded",
                   timing="pending" if p == source else "excluded", solo_paths=0) for p in sources]
    selected, = [row for row in status if row["selected"]]
    tables = defaultdict(list)
    output.mkdir(mode=0o700)
    try:
        selected["diagnostics"] = "incomplete"
        batches = [base / f"{source.stem}-diag-{arm}" for arm in pages.ARMS]
        report = pages.report(source, batches, manifest, run=run)
        check(report["graph"] == selected["digest"] and list(report["runs"]) == list("SDI"),
              "changed graph or incomplete diagnostics")
        suite.observations(source.stem, report, tables)
        selected["diagnostics"] = "verified"
        selected["timing"] = "incomplete"
        runs, cuts = cost.matrix(base, source, list(cost.ORDER), run=run, solo=False)
        check([(r["round"], r["variant"]) for r in runs] ==
              [(rnd, arm) for rnd, order in cost.ORDER.items() for arm in order],
              "missing or reordered timing groups")
        check(all(r["source"] == r["digest"] == selected["digest"] and not r["solo"]
                  and r["build"] == report["build"] and r["backing"] == report["runs"]["S"]["backing"]
                  for r in runs), "different graph, build or backing")
        serial(tables["diagnostics"] + runs)
        tables["effects"].extend(suite.effects(runs))
        tables["cost"].extend(runs)
        tables["saves"].extend(cuts)
        selected["timing"] = "verified"
    finally:
        dump(output / "status.csv", status)
        for name, rows in tables.items():
            dump(output / (name + ".csv"), rows)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("mode", choices=("run", "report"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    compare(args.base, args.output, run=args.mode == "run")
