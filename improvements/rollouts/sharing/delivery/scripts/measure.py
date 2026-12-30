"""Run matched C4 delivery sessions or audit the private receipts after teardown."""
import argparse
import json
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.runner.backends import STREAM_BUILD
from evaluation.workloads.runner.engine import observable
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.main_report import measure
from evaluation.workloads.runner.metrics import M, blocks, metrics
from evaluation.workloads.runner.policy import DELIVERY
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.waves import memory_bins
from evaluation.workloads.tasks.c4.c4_delivery import CHECK_RESTORED, PUBLISH
from improvements.rollouts.runtime.readiness.scripts.audit import validate_ready
from improvements.rollouts.runtime.readiness.scripts.run import execute

ORDERS = {"r1": "SC", "r2": "CS"}


def outputs(folder, events):
    """Bind the byte counts to the successful frozen feedback, not arbitrary logs."""
    commands = {PUBLISH: "publish", CHECK_RESTORED: "restore"}
    by_id = {e["event_id"]: e for e in events if e["kind"] in ("TOOL", "VERIFY")}
    seen = {}
    with (folder / "feedback.jsonl").open() as stream:
        for raw in stream:
            row = json.loads(raw)
            if row["command"] not in commands:
                continue
            name, action = row["branch"].split("-")
            event = by_id[row["event"]]
            result = observable(row["actual"], command=row["command"])
            check(commands[row["command"]] == action and event["branch_id"] == row["branch"]
                  and name in ("alpha", "beta") and row["branch"] not in seen
                  and event["feedback_id"] == identity(result) and result["exit_code"] == 0,
                  "unexpected delivery feedback")
            count, size, *extra = result["stdout"].split()
            check((action == "restore" and int(count) == 9898 and int(size) == 817461269
                   and extra == ["24832e9d1785a59044b5395d3d8f439ef50456f1ca6fefd9e67029dacef09ed7"])
                  or (action == "publish" and not extra and min(int(count), int(size)) > 0), "invalid artifact")
            seen[row["branch"]] = dict(files=int(count), bytes=int(size))
    check(len(seen) == 4 and seen["alpha-publish"] != seen["beta-publish"], "missing or identical deliveries")
    return seen


def phases(r, samples):
    events = r["events"]
    saved = {e["branch_id"]: e for e in events if e["kind"] == "SNAPSHOT"}
    exits = {e["branch_id"]: e["end_ns"] for e in events if e["kind"] == "RETIRE"}
    forks = [e for e in events if e["kind"] == "FORK"]
    check(len(forks) == 6 and all(exits[e["parent_branch_id"]] <= e["start_ns"] for e in forks),
          "parent VM still present")
    first = min(e["start_ns"] for e in forks)
    last = min(e["start_ns"] for e in forks if e["parent_branch_id"] != "setup")
    start = min(saved[b]["start_ns"] for b in ("alpha", "beta"))
    stop = max(saved[b]["end_ns"] for b in ("alpha", "beta"))
    check(0 < first < start < stop <= last < r["elapsed_ns"], "overlapping waves")
    bounds = [0, first, start, last, r["elapsed_ns"]]
    windows = memory_bins(samples, r["rollout_start_monotonic_ns"], bounds)[1:-1]
    stages = {}
    for label, data in zip(("setup", "develop", "save_and_retire", "delivery"), windows, strict=True):
        seconds = data["covered_ns"] / 1e9
        stages[label] = dict(seconds=seconds, avg_gib=data["gib_s"] / seconds,
                             sampled_peak_gib=data["peak_B"] / 2**30)
    tools = [e for e in events if e["kind"] == "TOOL"]
    consumers = {e["branch_id"]: dict(tool_ms=e["elapsed_ns"] / 1e6, root_read_mib=blocks(e, "read") / M)
                 for e in tools if e["branch_id"] not in saved}
    check(len(consumers) == 4, "missing consumer")
    cuts = {}
    for name, event in saved.items():
        cap, t = event["dax"]["capture"], event["timing"]
        active = r["variant"] == "C"
        check(cap["guest_root"]["incremental_dax"] is active and cap["handoff_enabled"] is active,
              "wrong capture policy")
        finished = max(e["end_ns"] for e in tools if e["branch_id"] == name)
        check(finished <= event["start_ns"], "premature save")
        cuts[name] = dict(ram_mib=event["ram_layers"][-1]["size"] / M,
                          after_submit_ms=(event["start_ns"] - finished) / 1e6,
                          increment_mib=cap["incremental_installed_pages"] / 256,
                          handoff_ms=cap["handoff_ns"] / 1e6, snapshot_ms=event["elapsed_ns"] / 1e6,
                          export_ms=t["ram_export_ns"] / 1e6, sync_ms=t["ram_sync_ns"] / 1e6)
    return dict(stages=stages, cuts=cuts, consumers=consumers, candidate_save_span_ms=(stop-start) / 1e6,
                candidate_ram_mib=sum(cuts[k]["ram_mib"] for k in ("alpha", "beta")))


def report(base, rnd, arm):
    batch = base / f"{rnd}-{arm}"
    manifest = json.loads((base / "manifest.json").read_bytes())
    check(build_identity(manifest) == manifest["build_id"]
          and manifest["standard_kvm"]["build"] == STREAM_BUILD, "wrong build")
    validate_ready(batch, manifest, [(DELIVERY.stem, arm)], 20)
    folder = batch / "replay" / DELIVERY.stem / arm
    prepared = json.loads((folder / "prepared-cache.json").read_bytes())
    payload = sorted((f["device"], f["inode"], f["size"], f["mtime_ns"]) for f in prepared["files"]
                     if not f["path"].endswith(".json"))
    target = json.loads((batch / "target.json").read_bytes())
    raw = (folder / "result.json").read_bytes()
    row, _ = measure(folder, read_graph(DELIVERY), target, raw)
    r = json.loads(raw)
    common = metrics(r)
    check(payload and row["build"] == manifest["build_id"] and common["passed"] == common["live"] == 4
          and not any(row[k] for k in ("cap_hits", "oom", "oom_kill")), "incomplete concurrent replay")
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        samples = [json.loads(line) for line in stream]
    out = {k: row[k] for k in ("digest", "build", "result_sha256", "arm", "seconds", "peak_gib", "avg_gib",
                               "gib_s", "peak_lo_ms", "peak_hi_ms", "restore_mean_ms", "cap_hits", "oom")}
    out.update({k: common[k] for k in ("calls", "passed", "read_mib", "write_mib", "ram_mib")})
    return dict(out, round=rnd, backing=identity(payload), artifacts=outputs(folder, r["events"]),
                **phases(r, samples))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("mode", choices=("run", "report"))
    parser.add_argument("rounds", nargs="+", choices=ORDERS)
    args = parser.parse_args()
    base = args.base.resolve(strict=True)
    rows = []
    for rnd in args.rounds:
        for arm in ORDERS[rnd]:
            if args.mode == "run":
                execute(base, f"{rnd}-{arm}", [(DELIVERY.stem, arm)], caps={DELIVERY.stem: 12},
                        quiet_intervals=20, expected_build=STREAM_BUILD)
            row = report(base, rnd, arm)
            check(not rows or all(row[k] == rows[0][k] for k in ("artifacts", "backing", "build", "digest")),
                  "mismatched deliveries or image backing")
            rows.append(row)
    if args.mode == "report":
        print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
