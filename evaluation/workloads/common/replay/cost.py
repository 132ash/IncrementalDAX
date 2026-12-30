"""Check one clean S/D/I run per shared graph and the registered historical matrices."""
import argparse
from collections import Counter
import json
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.runner.audit import clear_samples
from evaluation.workloads.runner.backends import CLEAR_BUILD, SHARED_READ_BUILDS
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.main_report import measure
from evaluation.workloads.runner.metrics import blocks, dump, metrics
from evaluation.workloads.runner.run import approved_rollout, read_graph
from evaluation.workloads.runner.waves import memory_bins
from evaluation.workloads.common.graphs.suffix import leaves, single
from evaluation.workloads.common.sampling import flash
from evaluation.setup.experiment.readiness import validate_ready
from evaluation.setup.experiment.readiness import execute
from evaluation.workloads.common.replay.receipts import release_runtime, serial, shared_seed, verify

ORDER = {"r1": "SDI", "r2": "IDS"}
SHARED_ROUNDS = ("r1",)


def shared(graph):
    """Check physical replay waves before any cell, including standalone matrix calls."""
    if graph.get("source", graph).get("schedule") not in flash.FOUR_WAY:
        return False
    check("leaf" not in graph and graph["strategy"] != "rollout-single",
          "shared batches replay complete graphs only")
    widths = [len(w["paths"]) for w in graph["waves"]]
    check(widths and min(widths) > 0 and max(widths) == 4,
          "shared replay requires a peak wave of four VMs")
    return True


def intervals(events):
    """Union of times with >=2 restored VMs working, and with >=1 for solo comparisons."""
    changes = Counter()
    restored = {e["branch_id"]: e for e in events if e["kind"] == "FORK"}
    exits = {e["branch_id"]: e for e in events if e["kind"] == "RETIRE"}
    for branch, e in restored.items():
        check(exits[e["parent_branch_id"]]["end_ns"] <= e["start_ns"]
              and e["end_ns"] <= exits[branch]["start_ns"], "overlapping owner or negative work")
        changes[e["end_ns"]] += 1
        changes[exits[branch]["start_ns"]] -= 1
    active = 0
    for time in sorted(changes):
        active += changes[time]
        yield time, active
    check(active == 0, "incomplete retire")


def overlap(r, samples):
    times = list(intervals(r["events"]))
    bins = memory_bins(samples, r["rollout_start_monotonic_ns"], [t for t, _ in times])
    out = {}
    for threshold, prefix in ((1, "successor"), (2, "concurrent")):
        windows = [b for (_, n), b in zip(times, bins[1:], strict=True) if n >= threshold]
        seconds = sum(w["covered_ns"] for w in windows) / 1e9
        area = sum(w["gib_s"] for w in windows)
        out[prefix+"_s"] = seconds
        out[prefix+"_gib_s"] = area
        out[prefix+"_avg_gib"] = area / seconds if seconds else None
    return out


def read(path):
    return json.loads(path.read_bytes())


def report(base, batch, label, arm, graph, rnd, variant, *, shared_reads=False):
    if shared_reads:
        from evaluation.workloads.tasks.c4.shared_reads import GROUP, DIGEST, LABEL
        check((batch, label, arm, graph["digest"], rnd, variant) ==
              (base / GROUP, LABEL, "C", DIGEST, "trial", "I"), "not a shared reader trial")
    expected = SHARED_READ_BUILDS if shared_reads else (CLEAR_BUILD,)
    manifest = read(base / "manifest.json")
    check(build_identity(manifest) == manifest["build_id"] and
          manifest["standard_kvm"]["build"] in expected, "different installation")
    ready = validate_ready(batch, manifest, [(label, arm)], 20)
    folder = batch / "replay" / label / arm
    target = read(batch / "target.json")
    data = (folder / "result.json").read_bytes()
    r = json.loads(data)
    row, _ = measure(folder, graph, target, data, clear=variant == "D")
    common = metrics(r)
    evidence = verify(folder, manifest, graph, target, ready, r)
    check(row["build"] == manifest["build_id"] and not any(row[k] for k in ("cap_hits", "oom", "oom_kill")),
          "failed run or wrong build")
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        samples = [json.loads(line) for line in stream]
    columns = ("digest", "build", "result_sha256", "seconds", "peak_gib", "avg_gib", "gib_s", "peak_ambiguous",
               "tool_mean_ms", "tool_p95_ms", "checkpoint_sum_ms", "restore_mean_ms", "first_count",
               "first_mean_ms", "first_p95_ms", "cap_hits", "oom", "oom_kill")
    out = dict(graph=label, round=rnd, variant=variant, position=1 if shared_reads else ORDER[rnd].index(variant)+1,
               **evidence, **{k: row.get(k) for k in columns}, **overlap(r, samples))
    out.update(source=graph.get("source", graph)["digest"], solo=int("leaf" in graph))
    if shared(graph):
        check(r["peak_live"] == max(len(w["paths"]) for w in graph["waves"]), "wrong VM concurrency")
        out["peak_live"] = r["peak_live"]
    out.update({k: common[k] for k in ("calls", "ends", "passed", "saves", "read_mib", "write_mib", "ram_mib")})
    events = r["events"]
    passes = clear_samples(r)
    out.update(clear_ms=sum(v["scan_ns"] + v["confirm_ns"] for v in passes.values()) / 1e6,
               **{k: sum(v[k] for v in passes.values()) for k in ("attempted", "cleared", "skipped", "resident")})
    for kind in ("TOOL", "SCORE", "ARTIFACT", "VERIFY"):
        ops = [e for e in events if e["kind"] == kind]
        out[kind.lower()+"_root_read_mib"] = sum(blocks(e, "read") for e in ops) / 2**20
        out[kind.lower()+"_root_write_mib"] = sum(blocks(e, "write") for e in ops) / 2**20
    cuts = []
    for save in events:
        if save["kind"] != "SNAPSHOT":
            continue
        name = save["branch_id"]
        cap = save["dax"]["capture"]
        check(cap["guest_root"]["incremental_dax"] is (variant == "I")
              and cap["handoff_enabled"] is (variant == "I"), "wrong incremental policy")
        cuts.append(dict(graph=label, round=rnd, variant=variant, cut=name,
                         snapshot_ms=save["elapsed_ns"]/1e6, ram_mib=save["ram_layers"][-1]["size"]/2**20,
                         installed=cap["incremental_installed_pages"], **passes.get(name, {})))
    if "leaf" in graph:
        name = graph["leaf"]
        begin = next(e["start_ns"] for e in events if e["kind"] == "FORK" and e["branch_id"] == name)
        end = next(e["end_ns"] for e in events if e["kind"] == "RETIRE" and e["branch_id"] == name)
        part = memory_bins(samples, r["rollout_start_monotonic_ns"], [begin, end])[1]
        out.update(leaf=name, parent=graph["waves"][-1]["paths"][0]["parent"],
                   suffix_s=(end-begin)/1e9, suffix_gib_s=part["gib_s"],
                   suffix_avg_gib=part["gib_s"]*1e9/(end-begin), sharing_bytes=0)
    return out, cuts


def matrix(base, source, rounds=None, run=False, solo=False):
    original = read_graph(source)
    inventory = approved_rollout(source, original)
    check(source in inventory and source.parent.parent == base, "expected an approved full graph")
    current = shared(original)
    if rounds is None:
        rounds = SHARED_ROUNDS if current else tuple(ORDER)
    if current:
        check(tuple(rounds) == SHARED_ROUNDS and not solo, "shared replay requires one S/D/I round without solos")
    if run:
        shared_seed(base)
    graphs = {source.stem: (source, original)}
    if solo and leaves(original):
        directory = base / "solo"
        if run:
            directory.mkdir(mode=0o700, exist_ok=True)
        for name in leaves(original):
            label = source.stem + "-solo-" + name
            path = directory / (label + ".json")
            graph = single(original, name)
            if run:
                if not path.exists():
                    with path.open("xb") as stream:
                        stream.write(canonical(graph))
                check(read_graph(path) == graph, "changed solo projection")
            graphs[label] = path, graph
    rows, cuts, counts = [], [], {}
    for rnd in rounds:
        for label, (path, graph) in list(graphs.items())[::1 if rnd == "r1" else -1]:
            for variant in ORDER[rnd]:
                arm = "C" if variant == "I" else "S"
                name = f"{label}-{rnd}-{variant}"
                batch = base / name
                fresh = run and not batch.exists()
                if fresh:
                    paths = {p.stem: p for p in inventory}
                    paths[label] = path
                    execute(base, name, [(label, arm)], caps=dict.fromkeys(paths, 12), graph_paths=paths,
                            quiet_intervals=20, expected_build=CLEAR_BUILD, clear=variant == "D")
                row, saves = report(base, batch, label, arm, graph, rnd, variant)
                check(not rows or all(rows[0][k] == row[k] for k in ("backing", "build")), "unmatched runs")
                current = tuple(row[k] for k in ("digest", "calls", "saves", "ends", "passed"))
                check(counts.setdefault(label, current) == current, "graph or verdict drift")
                rows.append(row)
                cuts.extend(saves)
                serial(rows)
                if fresh:
                    release_runtime(batch / "replay" / label / arm, row)
    return rows, cuts


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("base", type=Path)
    p.add_argument("graph", type=Path)
    p.add_argument("mode", choices=("run", "report"))
    p.add_argument("--rounds", choices=ORDER, nargs="+")
    p.add_argument("--solo", action="store_true")
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    check(args.output or args.mode == "run", "missing report destination")
    check(not args.rounds or len(set(args.rounds)) == len(args.rounds), "duplicate round")
    rows, cuts = matrix(args.base.resolve(strict=True), args.graph.resolve(strict=True),
                        args.rounds, args.mode == "run", args.solo)
    if args.output:
        args.output.mkdir(mode=0o700)
        dump(args.output / "cost.csv", rows)
        dump(args.output / "saves.csv", cuts)
