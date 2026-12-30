"""Time whole replays without the page probe. Recompute the fork split offline."""
import argparse
import json
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.runner.backends import STREAM_BUILD
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.main_report import measure
from evaluation.workloads.runner.metrics import blocks, metrics
from evaluation.workloads.runner.policy import SMOKE
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.waves import memory_bins
from improvements.rollouts.runtime.readiness.scripts.audit import validate_ready
from improvements.rollouts.runtime.readiness.scripts.run import execute


def report(base, name, arm):
    graph = read_graph(SMOKE)
    batch = base / name
    manifest = json.loads((base / "manifest.json").read_bytes())
    check(build_identity(manifest) == manifest["build_id"]
          and manifest["standard_kvm"]["build"] == STREAM_BUILD, "wrong installation")
    validate_ready(batch, manifest, [(SMOKE.stem, arm)], 20)
    folder = batch / "replay" / SMOKE.stem / arm
    target = json.loads((batch / "target.json").read_bytes())
    raw = (folder / "result.json").read_bytes()
    row, _ = measure(folder, graph, target, raw)
    r = json.loads(raw)
    common = metrics(r)
    prepared = json.loads((folder / "prepared-cache.json").read_bytes())
    payload = sorted((f["device"], f["inode"], f["size"], f["mtime_ns"]) for f in prepared["files"]
                     if not f["path"].endswith(".json"))
    check(row["build"] == manifest["build_id"] and common["passed"] == common["distinct_patches"] == 2
          and common["live"] == 2, "unpaired replay or missing independent scripts")
    events = r["events"]
    save, = [e for e in events if e["kind"] == "SNAPSHOT"]
    fork = min(e["start_ns"] for e in events if e["kind"] == "FORK")
    check(save["end_ns"] <= fork and all(e["end_ns"] <= fork for e in events
          if e["branch_id"] == "setup" and e["kind"] == "RETIRE"), "parent still running")
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        samples = [json.loads(line) for line in stream]
    _, prefix, suffix, _ = memory_bins(samples, r["rollout_start_monotonic_ns"], [0, fork, r["elapsed_ns"]])
    out = {k: row[k] for k in ("arm", "digest", "build", "result_sha256", "seconds", "avg_gib", "peak_gib",
                               "peak_lo_ms", "peak_hi_ms", "gib_s", "checkpoint_mean_ms", "restore_mean_ms",
                               "first_mean_ms", "cap_hits", "oom", "oom_kill")}
    out.update({k: common[k] for k in ("calls", "passed", "distinct_patches", "ram_mib", "read_mib")})
    out.update(backing_identity=identity(payload), files=len(payload))
    capture = save["dax"]["capture"]
    check(capture["guest_root"]["incremental_dax"] is (arm != "S")
          and capture["handoff_enabled"] is (arm == "C"), "wrong capture policy")
    out.update({k: capture[k] for k in ("installed_pages", "incremental_installed_pages")})
    for label, window in (("prefix", prefix), ("suffix", suffix)):
        tools = [e for e in events if e["kind"] == "TOOL" and (e["branch_id"] == "setup") == (label == "prefix")]
        seconds = window["covered_ns"] / 1e9
        out[label] = dict(seconds=seconds, avg_gib=window["gib_s"] / seconds,
                          sampled_peak_gib=window["peak_B"] / 2**30,
                          tool_root_read_mib=sum(blocks(e, "read") for e in tools) / 2**20,
                          sigpipe=sum(e["exit_code"] == 141 for e in tools))
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("mode", choices=("run", "report"))
    parser.add_argument("arms", nargs="+", choices=("S", "M", "C"))
    args = parser.parse_args()
    base = args.base.resolve(strict=True)
    if args.mode == "run":
        for arm in args.arms:
            execute(base, "r1-" + arm, [(SMOKE.stem, arm)], caps={SMOKE.stem: 12},
                    quiet_intervals=20, expected_build=STREAM_BUILD)
    else:
        print(json.dumps([report(base, "r1-" + arm, arm) for arm in args.arms], indent=2))
