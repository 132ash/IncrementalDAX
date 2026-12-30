"""One independent, uninstrumented I trial and the original C4 D/I receipts."""
import argparse
from pathlib import Path

from evaluation.setup import (batched_report_build, combined_build, dax_readahead_build, dax_scan_build, free_report_build,
                              light_read_build, live_report_build, native_ra_build, shared_reads_build)
from evaluation.setup.experiment import prepare, readiness
from evaluation.workloads.common.replay import cost, receipts, suite
from evaluation.workloads.runner.backends import (BATCHED_REPORT_BUILD, DAX_RA_BUILD, DAX_SCAN_BUILD, DERIVATIVES,
                                                 FREE_REPORT_BUILD, LIVE_REPORT_BUILD,
                                                 LIGHT_READ_BUILD, NATIVE_RA_BUILD, SHARED_READ_BUILDS)
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.tasks.c4.shared_reads import DIGEST, GROUP, LABEL, ORDER

HISTORY = {
    "D": "e33c4805e175d65dce0240e09cbe6c8d571c49a90d5680e65187e7c64e4e7b7d",
    "I": "a7c9b452230b649d2394df67a4c45c155a2e67f64504161b6db44e7d56a6c3ed",
}


def signature(cache, manifest):
    """The old inodes were released. Compare the recipe, layer names and sizes."""
    files = []
    for item in cache["files"]:
        if not item.get("shared", not item.get("metadata")):
            continue
        path = Path(item["path"])
        name = path.parent.name if path.name == "overlaybd.commit" else path.name
        if name.startswith("upper-"):
            name = "upper" + path.suffix
        files.append((name, item["size"]))
    return identity([prepare.recipe(cache["spec"], manifest), sorted(files)])


def inputs(base, control):
    check(base != control and base.is_absolute() and control.is_absolute(), "use a separate trial")
    status, shared = suite.plan(base, scope="c4")
    old, _ = suite.plan(control, scope="c4")
    path = base / "frozen" / (LABEL + ".json")
    check(shared and len(status) == 3 and list(status.values()) == list(old.values())
          and status[path]["digest"] == DIGEST, "changed C4 registration or graph")
    graph = read_graph(path)
    before = cost.read(control / "manifest.json")
    manifest = cost.read(base / "manifest.json")
    check(manifest["standard_kvm"]["build"] in SHARED_READ_BUILDS
          and before["build_id"] == shared_reads_build.PARENT
          and {k for k, v in manifest["artifacts"].items()
               if before["artifacts"][k]["sha256"] != v["sha256"]} == {"kernel"}, "unexpected binaries")
    rows, saves = [], []
    for variant, arm in (("D", "S"), ("I", "C")):
        batch = control / f"{LABEL}-r1-{variant}"
        row, cuts = cost.report(control, batch, LABEL, arm, graph, "r1", variant)
        check(row["result_sha256"] == HISTORY[variant], "wrong historical receipt")
        cache = cost.read(batch / "replay" / LABEL / arm / "prepared-cache.json")
        row["recipe"] = signature(cache, before)
        rows.append(row)
        saves.extend(cuts)
    check(rows[0]["recipe"] == rows[1]["recipe"], "mismatched original seeds")
    trial = dict(build=manifest["build_id"], digest=DIGEST, controls=HISTORY,
                 recipe=rows[0]["recipe"], graphs=[v["digest"] for v in status.values()])
    return trial, graph, rows, saves, {p.stem: p for p in status}


def launch(base, control):
    trial, _, _, _, paths = inputs(base, control)
    build = cost.read(base / "manifest.json")["standard_kvm"]["build"]
    builder = {NATIVE_RA_BUILD: native_ra_build, LIGHT_READ_BUILD: light_read_build,
               FREE_REPORT_BUILD: free_report_build, LIVE_REPORT_BUILD: live_report_build,
               BATCHED_REPORT_BUILD: batched_report_build, DAX_RA_BUILD: dax_readahead_build,
               DAX_SCAN_BUILD: dax_scan_build}.get(build, shared_reads_build)
    _, parent, sources, flags, _ = builder.sources()
    _, installed = combined_build.installed(parent, sources, flags, {"kernel"})
    check(installed == cost.read(base / "manifest.json"), "trial installation drift")
    receipts.shared_seed(base)
    seed, = (base / "seed/prepared-caches/idax-full").glob("*.json")
    check(signature(cost.read(seed), installed) == trial["recipe"], "incompatible C4 backing recipe")
    check(not (base / GROUP).exists(), "reserved or attempted trial")
    with (base / "shared-reads.json").open("xb") as stream:
        stream.write(canonical(trial) + b"\n")
    readiness.execute(base, GROUP, ORDER, caps=dict.fromkeys(paths, 12), graph_paths=paths,
                      quiet_intervals=20, expected_build=build)


def report(base, control, out, compare=None):
    from hashlib import sha256
    import json
    from math import isclose

    from evaluation.workloads.runner.metrics import dump
    from . import memory

    trial, graph, rows, saves, _ = inputs(base, control)
    check(trial == cost.read(base / "shared-reads.json"), "changed trial registration")
    batch = base / GROUP
    new, cuts = cost.report(base, batch, LABEL, "C", graph, "trial", "I", shared_reads=True)
    cache = cost.read(batch / "replay" / LABEL / "C/prepared-cache.json")
    new["recipe"] = signature(cache, cost.read(base / "manifest.json"))
    check(all(new[k] == rows[0][k] == rows[1][k] for k in
              ("recipe", "digest", "source", "solo", "peak_live", "calls", "ends", "passed", "saves")),
          "work or preparation differs")
    rows.append(new)
    saves.extend(cuts)
    receipts.serial(rows)
    phases, peaks, tools, checks = {}, [], [], []
    build = cost.read(base / "manifest.json")["standard_kvm"]["build"]
    features = DERIVATIVES[build]
    windows = [] if "live_report" in features and compare else None
    fragments = live = None
    for name, group, arm, row in zip(("D", "I", "shared"), (control / (LABEL + "-r1-D"),
            control / (LABEL + "-r1-I"), batch), ("S", "C", "C"), rows, strict=True):
        folder = group / "replay" / LABEL / arm
        result = cost.read(folder / "result.json")
        if name == "shared" and "free_report" in features:
            from .readahead import free_blocks, live_blocks
            fragments = list(free_blocks(result))
            if "live_report" in features:
                live = live_blocks(result)
        data = (folder / "monitor/host-timeseries.jsonl").read_bytes()
        series = [json.loads(line) for line in data.splitlines()]
        if windows is not None and name == "D":
            from .readahead import terminal_windows
            windows.extend(terminal_windows(name, row["result_sha256"], result, series))
        # Only the monitor boundary samples contain cgroup I/O counters.
        io = result["io_delta"]
        check(io["rios"] > 0 and all(series[-1]["io_stat"][k] - series[0]["io_stat"][k] == io[k]
              for k in ("rbytes", "rios")), "cgroup reads disagree with monitor boundaries")
        row.update(read_ios=io["rios"], read_kib_per_io=io["rbytes"]/io["rios"]/1024,
                   cpu_s=result["host_total_cpu"]["usage_usec"]/1e6,
                   reclaim_scans=result["pressure"]["pgscan"])
        origin = result["rollout_start_monotonic_ns"]
        spans = memory.phases(result["events"], result["elapsed_ns"])
        phases[name] = [dict(variant=name, **item) for item in memory.components(series, origin, spans)]
        check(isclose(sum(item["gib_s"] for item in phases[name]), row["gib_s"], rel_tol=1e-12),
              "incomplete memory integral")
        expected = {(p["id"], i): op["expected"] for w in graph["waves"] for p in w["paths"]
                    for i, op in enumerate(p["ops"]) if op["kind"] != "WAIT"}
        feedback = [e for e in result["events"] if "raw_feedback_id" in e]
        check(len(feedback) == len(expected) and {(e["branch_id"], e["index"]) for e in feedback}
              == set(expected), "incomplete feedback")
        row["feedback"] = len(feedback)
        row["exact"] = sum(e["raw_feedback_id"] == expected[e["branch_id"], e["index"]] for e in feedback)
        for e in feedback:
            if e["kind"] in ("TOOL", "VERIFY"):
                table = tools if e["kind"] == "TOOL" else checks
                table.append(dict(variant=name, branch=e["branch_id"], op=e["index"]+1,
                                  elapsed_s=e["elapsed_ns"]/1e9, guest_cpu_s=e.get("guest_cpu_s"),
                                  read_mib=cost.blocks(e, "read")/memory.MIB,
                                  write_mib=cost.blocks(e, "write")/memory.MIB))
        index = next(i for i, s in enumerate(series) if s["memory_peak"] == result["memory_peak_bytes"])
        check(index and not row["peak_ambiguous"], "unlocalized peak")
        for bound, sample in [("before", series[index-1]), ("after", series[index])]:
            when = sample["monotonic_ns"] - origin
            phase = next((p["phase"] for p in phases[name] if p["begin_s"] <= when/1e9 < p["end_s"]), "outside")
            peaks.append(dict(variant=name, bound=bound, phase=phase, at_s=when/1e9,
                              peak_mib=row["peak_gib"]*1024, current_mib=sample["memory_current"]/memory.MIB,
                              **{k+"_mib": sample["memory_stat"][k]/memory.MIB for k in memory.FIELDS},
                              series_sha256=sha256(data).hexdigest()))
    deltas = [memory.difference(b, c) for v in ("D", "I")
              for b, c in zip(phases[v], phases["shared"], strict=True)]
    if compare:
        from .readahead import backing
        extra = backing(control, base, *compare, rows, peaks, windows)
    out.mkdir(mode=0o700)
    for name, table in (("cost", rows), ("tools", tools), ("checks", checks), ("saves", saves),
                        ("peaks", peaks), ("delta", deltas),
                        ("phases", [p for parts in phases.values() for p in parts])):
        dump(out / (name + ".csv"), table)
    if fragments is not None:
        dump(out / "free.csv", fragments)
    if windows is not None:
        dump(out / "terminal.csv", windows)
    if live is not None:
        dump(out / "live.csv", live)
    if compare:
        dump(out / "backing.csv", extra)
    (out / "SHA256SUMS").write_text("".join(
        f"{sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in sorted(out.glob("*.csv"))))
    return new


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("control", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--compare", nargs=2, type=Path)
    args = parser.parse_args()
    if args.report:
        check(args.report.is_absolute() and args.report == args.report.resolve()
              and not args.report.is_relative_to(Path(__file__).resolve().parents[4]), "private output required")
        report(args.base, args.control, args.report, args.compare)
    else:
        check(not args.compare, "comparison requires a report")
        launch(args.base, args.control)
