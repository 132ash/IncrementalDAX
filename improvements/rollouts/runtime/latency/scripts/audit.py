"""Audit the two base mapping policies without pooling kernels or discarding tails."""
import argparse
from pathlib import Path
from statistics import geometric_mean, mean

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.main_report import measure
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import AGENT_CAPS, AGENT_DIR
from evaluation.workloads.runner.run import check_inputs
from improvements.rollouts.controlled.llm.scripts.matrix import phase_rows
from improvements.rollouts.runtime.readiness.scripts.cold import backing
from improvements.rollouts.runtime.readiness.scripts.firstread import read, rollout
from evaluation.setup.experiment.prepare import compare_vmm
from .matrix import GRAPHS, order, validated

SWEEPS = (("normal", "r1"), ("seq", "r1"), ("seq", "r2"), ("normal", "r2"))
METRICS = ("peak_gib", "avg_gib", "gib_s", "page_cache_sampled_peak_gib", "page_cache_avg_gib",
           "page_cache_gib_s", "tool_mean_ms", "child_mean_ms", "prefix_mean_ms", "checkpoint_mean_ms",
           "restore_mean_ms", "first_mean_ms", "seconds")
DIAGNOSTICS = ("io_some_s", "cpu_some_s", "cpu_s", "majfaults", "read_mib", "write_mib", "read_ios",
               "read_hint_requests", "read_hint_ms", "installed", "discard_acked", "handoff_ms", "ram_mib",
               "request_s", "shell_s")


def restore_breakdown(r):
    """Separate the eight candidate restores from the three single-path continuations."""
    lifecycle = [v for v in r["lifecycle"] if v["operation"] == "fork"]
    calls = {v["sandbox_id"]: v for v in lifecycle}
    check(len(calls) == len(lifecycle) == 11, "unmatched restore lifecycle")
    parts = {"child": [], "prefix": []}
    for event in r["events"]:
        if event["kind"] != "FORK":
            continue
        v = calls.pop(event["sandbox_id"])
        request, ready = v["restore_request_ns"], v["executable_ready_ns"]
        check(v["snapshot_id"] == event["snapshot_id"] and
              0 < request < request + v["reconnect_ns"] <= ready <= event["elapsed_ns"],
              "inconsistent restore timing")
        kind = "prefix" if event["branch_id"].startswith("cut") else "child"
        parts[kind].append((event["elapsed_ns"], request, v["reconnect_ns"]))
    check(not calls and len(parts["child"]) == 8, "unexpected restore split")
    return {f"{kind}_restore_{label}_ms": mean(ns) / 1e6
            for kind, events in parts.items()
            for label, ns in zip(("mean", "request", "reconnect"), zip(*events), strict=True)}


def compare(runs):
    by_run = {(row["policy"], row["round"], row["graph"], row["arm"]): row for row in runs}
    pairs = []
    for policy, rnd in SWEEPS:
        for graph in GRAPHS:
            s, i = (by_run[policy, rnd, graph, a] for a in "SI")
            check(s["build"] == i["build"] and s["digest"] == i["digest"], "unmatched controls")
            pair = dict(policy=policy, round=rnd, graph=graph, first="S" if s["position"] < i["position"] else "I")
            for key in METRICS:
                pair[key + "_pct"] = (i[key] / s[key] - 1) * 100
            pairs.append(pair)
    check(len(runs) == len(by_run) == 2*len(pairs), "unexpected denominator")
    summary = []
    for policy in ("normal", "seq"):
        for label in (*GRAPHS, "all"):
            group = [p for p in pairs if p["policy"] == policy and label in ("all", p["graph"])]
            row = dict(policy=policy, graph=label, pairs=len(group),
                       tools_over_5=sum(p["tool_mean_ms_pct"] > 5 for p in group),
                       wall_over_5=sum(p["seconds_pct"] > 5 for p in group))
            for key in METRICS:
                for arm in "SI":
                    row[arm + "_" + key] = geometric_mean(
                        by_run[policy, p["round"], p["graph"], arm][key] for p in group)
                row[key + "_pct"] = (row["I_" + key] / row["S_" + key] - 1) * 100
            summary.append(row)
    return pairs, summary


def audit(root):
    graphs = check_inputs(AGENT_DIR, AGENT_CAPS)
    roots = {"normal": root, "seq": root / "seq"}
    manifests = {k: read(v / "manifest.json") for k, v in roots.items()}
    compare_vmm(manifests["normal"], manifests["seq"])
    runs, phases, payloads, seeds = [], [], {}, {}
    end = 0
    for policy, rnd in SWEEPS:
        parent = roots[policy] / "seed"
        for pos, (name, graph, arm) in enumerate(order(rnd), 1):
            batch = roots[policy] / name
            folder = batch / "replay" / graph / arm
            check(list(batch.glob("replay/*/*/result.json")) == [folder / "result.json"], "extra graph")
            ready, detail, r = validated(batch, graph, arm, manifests[policy])
            target = read(batch / "target.json")
            check(target == dict(read(parent / "target.json"), repeat_of=str(parent),
                                 runtime_root=str(batch / "runtime")), "unmatched repeat batch")
            check(seeds.setdefault(policy, ready["prepared"]) == ready["prepared"], "preparation drift")
            check(ready["samples"][0]["ns"] > end, "overlapping or reordered replays")
            end = r["rollout_start_monotonic_ns"] + r["elapsed_ns"]
            cache, _, files = backing(folder)
            image = r["image"]["reference"].split("@")[-1]
            check(any(p["arm"] == arm and p["key"] == cache and p["image"] == image
                      for p in ready["prepared"]), "unmatched image")
            check(payloads.setdefault(graph, files) == files, "unmatched backing inodes")
            row, _ = measure(folder, graphs[graph], target, (folder / "result.json").read_bytes())
            check(row["page_cache_available"] and
                  row["result_sha256"] == detail["result_sha256"], "incomplete measurement")
            meta = dict(policy=policy, round=rnd, position=pos, graph=graph, arm=row["arm"])
            runs.append({**meta, "precheck_intervals": len(ready["samples"])-1, **row, **restore_breakdown(r),
                         **{k: detail[k] for k in DIAGNOSTICS}})
            samples = rollout.rows(folder / "monitor/host-timeseries.jsonl")
            phases.extend(phase_rows(folder, r, samples, meta))
    pairs, summary = compare(runs)
    tasks = {graphs[g]["input"]["spec"]["image"]["reference"].split("@")[-1]: g.split("-")[0]
             for g in GRAPHS}
    preparation = [dict(policy=k, task=tasks[item["image"]], arm="I" if item["arm"] == "C" else "S",
                        image=item["image"], prepare_s=item["elapsed_ns"]/1e9, logical_gib=item["size"]/2**30)
                   for k, items in seeds.items() for item in items]
    return dict(runs=runs, phases=phases, pairs=pairs, summary=summary, preparation=preparation)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    tables = audit(args.root.resolve(strict=True))
    args.output.mkdir(mode=0o700)
    for name, rows in tables.items():
        dump(args.output / (name + ".csv"), rows)
