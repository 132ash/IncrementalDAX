"""Compare three kernels on the same immutable files and frozen tool calls."""
import argparse
import csv
from pathlib import Path
from statistics import geometric_mean, mean

from evaluation.setup.sparse_build import changed
from evaluation.workloads.runner.backends import DEMAND_BUILD, READAHEAD_BUILD, STREAM_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import AGENT_CAPS, AGENT_DIR, AGENT_WIDTHS
from evaluation.workloads.runner.run import check_inputs
from improvements.rollouts.controlled.llm.scripts.matrix import QUIET, phase_rows
from improvements.rollouts.runtime.readiness.scripts.audit import tables
from improvements.rollouts.runtime.readiness.scripts.cold import backing
from improvements.rollouts.runtime.readiness.scripts.firstread import read
from improvements.rollouts.runtime.readiness.scripts.run import ROUNDS, execute

GRAPHS = ("sqlite-agent-patr", "hf-agent-patr", "hf-agent-bpo", "hf-agent-tvcache")
CAPS = {g: AGENT_CAPS[g] for g in GRAPHS}
BUILDS = {"ref": READAHEAD_BUILD, "new": STREAM_BUILD, "demand": DEMAND_BUILD}
SWEEPS = (("ref", "r1"), ("new", "r1"), ("new", "r2"), ("ref", "r2"),
          ("demand", "r1"), ("demand", "r2"))


def schedule(rnd):
    check(rnd in ROUNDS, "unknown sweep")
    return [(g, a) for i, g in enumerate(GRAPHS)
            for a in ("SC" if (i + ROUNDS.index(rnd)) % 2 == 0 else "CS")]


def manifests(base, *, demand=True):
    parent = read(base / "ref/manifest.json")
    flags = parent["standard_kvm"]
    check(flags["build"] == READAHEAD_BUILD and flags["firstread"] and flags["base"] and flags["indexed"],
          "wrong baseline")
    for variant, feature in (("new", "stream"), ("demand", "demand")):
        if not demand and variant == "demand":
            break
        candidate = read(base / variant / "manifest.json")
        new = candidate["standard_kvm"]
        check(new == dict(parent["standard_kvm"], build=BUILDS[variant],
                          file_rq_sha256=new["file_rq_sha256"], **{feature: True})
              and parent["parent_build_id"] == candidate["parent_build_id"]
              and changed(candidate["artifacts"], parent) == {"kernel"}
              and parent["optimization_inputs"].items() <= candidate["optimization_inputs"].items(),
              "unexpected change outside the guest")
        parent = candidate


def audit(base):
    manifests(base)
    shared, results, end = {}, {}, 0
    for variant, rnd in SWEEPS:
        folder = base / variant / rnd
        check(read(folder / "ready.json")["samples"][0]["ns"] > end, "sweep order changed")
        for graph, arm in schedule(rnd):
            run = folder / "replay" / graph / arm
            r = read(run / "result.json")
            end = r["rollout_start_monotonic_ns"] + r["elapsed_ns"]
            original = backing(run)[2]
            task = graph.split("-", 1)[0]
            check(shared.setdefault(task, original) == original, "different immutable backing files")
    for variant, build in BUILDS.items():
        data = tables(base / variant, caps=CAPS, tasks=("hf", "sqlite"),
                      strategies=tuple(AGENT_WIDTHS), order_for=schedule, quiet_intervals=QUIET,
                      phase_rows=phase_rows, expected_build=build)
        for table in ("runs", "pairs", "phases", "host", "preparation"):
            results.setdefault(table, []).extend(dict(variant=variant, **r) for r in data[table])
    results["comparison"] = comparison(results)
    return results


def comparison(data):
    """Separate historical workload changes from the same-file kernel comparison."""
    series = {"controlled": "runtime/readiness", "agent": "controlled/llm", **dict.fromkeys(BUILDS)}
    metrics = ("tool_mean_ms", "child_ms", "prefix_tool_s", "seconds", "peak_gib", "avg_gib", "gib_s")
    rows = []
    def historical(folder, name):
        path = Path(__file__).resolve().parents[3] / folder / "results" / (name + ".csv")
        with path.open(newline="") as stream:
            return list(csv.DictReader(stream))
    for version, folder in series.items():
        graphs = [g.replace("-agent-", "-explore-") if version == "controlled" else g for g in GRAPHS]
        def extract(name, phase=None):
            selected = historical(folder, name) if folder else [r for r in data[name] if r["variant"] == version]
            records = [r for r in selected if r["graph"] in graphs and (not phase or r["phase"] == phase)]
            index = {(r["graph"], r["round"], r["arm"]): r for r in records}
            check(len(index) == len(records) == 4 * len(graphs), "incomplete comparison")
            return index
        runs = extract("runs")
        cuts = {f"cut{i}": extract("phases", f"cut{i}") for i in range(4)}
        first = cuts["cut0"]
        for name, group in (("sqlite-patr", graphs[:1]), ("hf-patr", graphs[1:2]),
                            ("hf-bpo", graphs[2:3]), ("hf-tvcache", graphs[3:]), ("hf-all", graphs[1:])):
            row = dict(variant=version, group=name, pairs=2 * len(group))
            keys = [(g, rnd) for g in group for rnd in ROUNDS]
            for g, rnd in keys:
                s, i = (runs[g, rnd, arm] for arm in "SI")
                check(s["digest"] == i["digest"] and s["build"] == i["build"], "unpaired observations")
            for arm in "SI":
                for metric in metrics:
                    row[arm + "_" + metric] = geometric_mean(float(runs[g, rnd, arm][metric]) for g, rnd in keys)
                for metric in ("read_hint_requests", "read_hint_ms", "read_hint_mib"):
                    row[arm + "_" + metric] = mean(float(runs[g, rnd, arm][metric]) for g, rnd in keys)
                for metric in ("seconds", "majfaults", "io_some_s"):
                    row[arm + "_cut0_" + metric] = mean(float(first[g, rnd, arm][metric]) for g, rnd in keys)
            for metric in metrics:
                row[metric + "_pct"] = 100 * (row["I_" + metric] / row["S_" + metric] - 1)
            # Attribution must be additive, unlike the ratios above. Take
            # arithmetic means of paired differences in total tool time.
            def delta(records, metric, scale):
                return mean(scale * (float(records[g, rnd, "I"][metric]) - float(records[g, rnd, "S"][metric]))
                            for g, rnd in keys)
            row["tools_delta_ms"] = delta(runs, "tool_mean_ms", 12)
            row["children_delta_ms"] = delta(runs, "child_ms", 8)
            for cut, records in cuts.items():
                row[cut + "_delta_ms"] = delta(records, "seconds", 1000)
            check(abs(row["tools_delta_ms"] - row["children_delta_ms"]
                      - sum(row[c + "_delta_ms"] for c in cuts)) < 0.01, "tool decomposition mismatch")
            rows.append(row)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("action", choices=("run", "demand", "audit"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    base = args.base.resolve(strict=True)
    if args.action != "audit":
        check_inputs(AGENT_DIR, AGENT_CAPS)
        manifests(base, demand=args.action == "demand")
        for version, rnd in SWEEPS:
            if (version == "demand") != (args.action == "demand"):
                continue
            print("starting", version, rnd, flush=True)
            execute(base / version, rnd, schedule(rnd), caps=CAPS, quiet_intervals=QUIET,
                    expected_build=BUILDS[version])
    else:
        if not args.out:
            parser.error("audit requires a fresh output directory")
        output = audit(base)
        args.out.mkdir(mode=0o700, exist_ok=False)
        for name, rows in output.items():
            dump(args.out / (name + ".csv"), rows)
