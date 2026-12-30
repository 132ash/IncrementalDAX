"""Two position-matched sweeps of the frozen EPCC decisions on S and indexed C."""
import argparse
import csv
from pathlib import Path

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import AGENT_CAPS, AGENT_DIR, AGENT_TASKS, AGENT_WIDTHS, EXPLORE_TASKS
from evaluation.workloads.runner.run import check_inputs
from improvements.rollouts.runtime.readiness.scripts.audit import aggregates, tables
from improvements.rollouts.runtime.readiness.scripts.cold import phases
from improvements.rollouts.runtime.readiness.scripts.run import execute, ROUNDS

STRATEGIES = tuple(AGENT_WIDTHS)
QUIET = 20
CONTROLS = ("django", "xarray")


def schedule(rnd):
    check(rnd in ROUNDS, "unexpected round")
    order = []
    for j in range(3):
        for i, task in enumerate(AGENT_TASKS):
            label = task + "-" + STRATEGIES[(i+j) % len(STRATEGIES)]
            arms = "SC" if (i+j+ROUNDS.index(rnd)) % 2 == 0 else "CS"
            order.extend((label, a) for a in arms)
    return order


def phase_rows(folder, r, samples, key):
    # Source inspection may end before the second periodic sample. Keep that
    # duration with unknown pressure, never substitute a zero or drop a run.
    origin = r["rollout_start_monotonic_ns"]
    for e in r["events"]:
        if e["kind"] != "START" and not (e["kind"] == "TOOL" and e["branch_id"].startswith("cut")):
            continue
        count = sum(e["start_ns"] <= v["monotonic_ns"] - origin < e["end_ns"] for v in samples)
        if count < 2:
            yield dict(**key, phase="start" if e["kind"] == "START" else e["branch_id"],
                       seconds=e["elapsed_ns"]/1e9, points=count)
        else:
            yield from phases(folder, dict(rollout_start_monotonic_ns=origin, events=[e]),
                              samples, dict(key, points=count))


def summarize(pairs):
    for name, tasks in (("six", EXPLORE_TASKS), ("controls", CONTROLS)):
        group = [r for r in pairs if r["graph"].split("-", 1)[0] in tasks]
        for row in aggregates(group, (), ()):
            yield dict(row, group=name)


def previous(summary):
    # Compare the effect on matched tasks, never the runtime of different commands.
    src = Path(__file__).resolve().parents[3] / "runtime/readiness/results/summary.csv"
    with src.open(newline="") as stream:
        old = {x["graph"]: x for x in csv.DictReader(stream)}
    for row in summary:
        other = row["graph"].replace("-agent-", "-explore-")
        if row["graph"].split("-", 1)[0] in CONTROLS:
            continue
        out = dict(graph=row["graph"], reference=other)
        for k in ("peak_gib", "avg_gib", "gib_s", "tool_mean_ms", "child_ms", "seconds"):
            col = k + "_pct"
            out["controlled_" + col] = float(old[other][col])
            out["agent_" + col] = row[col]
            out[k + "_delta_pp"] = row[col] - float(old[other][col])
        yield out


def audit(base):
    data = tables(base, caps=AGENT_CAPS, tasks=AGENT_TASKS, strategies=STRATEGIES,
                  order_for=schedule, quiet_intervals=QUIET, phase_rows=phase_rows)
    data.pop("flagged")
    data["aggregate"].extend(summarize(data["pairs"]))
    data["comparison"] = list(previous(data["summary"]))
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("action", choices=(*ROUNDS, "audit"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    base = args.base.resolve(strict=True)
    if args.action == "audit":
        if not args.out:
            parser.error("audit requires a new --out directory")
        data = audit(base)
        args.out.mkdir(mode=0o700, exist_ok=False)
        for name, rows in data.items():
            dump(args.out / (name + ".csv"), rows)
    else:
        check_inputs(AGENT_DIR, AGENT_CAPS)
        execute(base, args.action, schedule(args.action), caps=AGENT_CAPS, quiet_intervals=QUIET)
