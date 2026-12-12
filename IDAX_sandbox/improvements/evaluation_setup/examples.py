"""Reproduce the same-host comparison from reviewed summaries, without model calls."""
import argparse
import csv
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "evaluation/AgentSandboxBench/scripts")]
from evaluation.rollout.comparison import (DIRECTIONS, MAIN_BACKENDS, paired_rows, value,
                                           verification_index, verification_run)

SHORT = dict(zip(MAIN_BACKENDS, 'ABC'))
METRICS = ("elapsed_ns", "tool_wall_ns", "memory_peak_bytes", "memory_gib_seconds", "host_cpu_usec",
           "rbytes", "wbytes", "major_faults", "commit_ns", "executable_ready_ns")


def subset(record, keys):
    return {k: record.get(k) for k in keys.split()}


def summarize(row, receipt, index):
    if (row["run_id"] != receipt["run_id"] or row["status"] != receipt["status"]
            or not receipt["cleanup_verified"] or receipt["normalization_receipt_consistent"] is False):
        raise ValueError("inconsistent run evidence")
    run = subset(row, "run_id build_id config_id guest_kernel_release status infra_status "
                      "pre_run_backing_resident_bytes image_cache_reused body_direct_io durable_flush")
    run.update(subset(receipt, "cleanup_verified reproduced strict_reproduced unverified verified_successes "
                                "verified_failures normalized_event_ids replay_equivalent"))
    run.update(backend=SHORT[row["backend"]], verification_run=verification_run(row, index)
               if row["source_split"] == "live_llm" else None,
               first_event=(receipt.get("first_difference") or {}).get("event_id"),
               vmm_cache=row["effective"]["vmm_cache"], verified=row["verified_rollouts"])
    if row["monitor_profile"] == "calibrated":
        run["phases"] = [dict(phase=o["label"].rsplit("-", 1)[0], event=o["generation"], branch=o["branch_id"],
                              **subset(o["calibration"], "live_vm_count total_host_pfn_bytes shared_vmm_pfn_bytes "
                                                         "monitor_pause_ns status"))
                         for o in row["monitor_records"] if o.get("calibration")]
    elif row["status"] == "PASS":
        run.update({k: value(row, k) for k in METRICS})
        run["wait_ns"] = row["timing"]["wait_requested_ns"]
        run["verify_ns"] = row["timing"]["by_kind_ns"].get("VERIFY") if row["verify"] else None
        run["group_ns"] = row["groups"]["g0"]["duration_ns"]
        forks = [e for e in row["events"] if e["kind"] == "FORK"]
        if forks:
            snap, = [e for e in row["events"] if e["kind"] == "SNAPSHOT"]
            run["setup_ns"] = snap["start_ns"] - row["groups"]["g0"]["first_arrival_ns"]
            run["snapshot_ns"] = snap["elapsed_ns"]
            run["fork_to_first_tool_ns"] = [
                min((e["start_ns"] - f["start_ns"] for e in row["events"]
                     if e["kind"] == "TOOL" and e["branch_id"] == f["branch_id"]), default=None) for f in forks]
    return run


def collect(folder):
    """Only consume matrix outputs and capture reports. Never copy a raw request or event."""
    from export_paper_artifacts import collect_records, audit_records
    def read_report(phase):
        name = "report-" + phase if fixture else phase + "-report"
        return json.loads((folder / (name + ".json")).read_text())

    fixture = (folder / "report-reference.json").exists()
    ref = read_report("reference")
    capture = ref["capture"]
    sample = subset(ref, "task_id campaign_id events_sha256 host_id feedback_policy source")
    sample.update(subset(capture, "samples successes verified_failures unverified distinct_paths infra_failures"))
    sample.update(subset(capture["model"], "requests retries reported_tokens estimated_cost_usd observed_wait_ns "
                                           "wait_components admission_stops"))
    sample["capture_ns"] = capture["timing"]["elapsed_ns"]
    sample["mean_live_vms"] = capture["timing"]["allocation_to_retire"]["mean"]
    sample["mean_requests"] = capture["model"]["inflight"]["mean"]
    sample["stops"] = [b["terminal_reason"] for b in capture["groups"]["g0"]["branches"].values() if b["sample"]]
    rows, phases = [], {}
    names = ["reference", "abc"] if fixture else ["reference", "verified", "light"]
    names.extend(sorted(d.name for d in folder.glob("calibrated*")
                        if d.is_dir() and re.fullmatch(r"calibrated[0-9]*", d.name)))
    for phase in names:
        if not (folder / phase).exists():
            continue
        report = read_report(phase)
        batch, inventory = collect_records(folder / phase)
        if (report["events_sha256"] != ref["events_sha256"] or report["synthetic"] != fixture
                or report["source"] != ("fixture" if fixture else "live_llm")
                or audit_records(batch, inventory)["status"] != "PASS"):
            raise ValueError("failed audit or campaign mismatch")
        for r, a in zip(batch, report["matrices"][-1]["attempts"], strict=True):
            if (r["source_split"] != report["source"] or r["verify"] != (phase != "light")
                    or r["monitor_profile"] != ("calibrated" if phase.startswith("calibrated") else "light")
                    or r["think_time"] != "recorded" or r["events_sha256"] != sample["events_sha256"]
                    or r["host_id"] != sample["host_id"] or r["cold"] or r["round"] != 1):
                raise ValueError("different measurement conditions")
            phases.setdefault(phase, []).append((r, a))
            if phase != "reference" and not fixture:
                rows.append(r)
    index = verification_index(rows)
    sample["runs"] = {k: [summarize(r, a, index) for r, a in v] for k, v in phases.items()}
    sample["eligible_pairs"] = sorted({SHORT[r["reference"]] + SHORT[r["target"]] for r in paired_rows(rows)
                                      if r["status"] == "PAIRED" and not r["verify"] and r["metric"] == "elapsed_ns"})
    return sample


def differences(sample):
    if sample["source"] != "live_llm":
        if sample["eligible_pairs"]:
            raise ValueError("fixture in live comparison")
        return
    verified = {r["run_id"]: r for r in sample["runs"].get("verified", [])}
    timed = {r["backend"]: r for r in sample["runs"].get("light", [])}
    ref, = sample["runs"]["reference"]
    for src, dest, scope in DIRECTIONS:
        a, b = SHORT[src], SHORT[dest]
        if a + b not in sample["eligible_pairs"]:
            continue
        if (ref["backend"] != "A" or ref["reproduced"] != sample["samples"] or ref["status"] != "PASS"
                or not ref["cleanup_verified"] or not ref["replay_equivalent"]):
            raise ValueError("failed reference")
        for row in (timed[a], timed[b]):
            check = verified[row["verification_run"]]
            if (not all(r["status"] == "PASS" and r["replay_equivalent"] and r["cleanup_verified"]
                        and r["wait_ns"] == sample["observed_wait_ns"] for r in (row, check))
                    or check["reproduced"] != sample["samples"] or check["verified"] != sample["samples"]
                    or check["verified_successes"] != sample["successes"]
                    or row["verified"] or any(row[k] != check[k] for k in ("backend", "config_id", "build_id"))):
                raise ValueError("unverified timing")
        if scope == "same_stack" and (timed[a]["build_id"] != timed[b]["build_id"]
                or any(r["body_direct_io"] is not True or r["durable_flush"] is not True for r in (timed[a], timed[b]))):
            raise ValueError("incompatible integrated builds")
        for key in METRICS:
            x, y = timed[a][key], timed[b][key]
            if x is not None and y is not None:
                yield [sample["task_id"], a + "->" + b, key, x, y, y - x, round(100*(y-x)/x, 4) if x else ""]


def plot(data, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    complete = [s for s in data if s["source"] == "live_llm" and s["eligible_pairs"] == ["AB", "AC", "BC"]]
    if not complete:
        raise ValueError("no complete comparison to plot")
    metrics = (("elapsed_ns", 1e9, "Elapsed (s)"), ("memory_peak_bytes", 2**30, "Peak (GiB)"),
               ("memory_gib_seconds", 1, "Memory (GiB·s)"))
    matplotlib.rcParams.update({"svg.hashsalt": "same-host", "svg.fonttype": "none"})
    fig, axes = plt.subplots(len(complete), 3, squeeze=False, figsize=(10, 3 * len(complete) + 1.1))
    fig.subplots_adjust(left=.14, right=.96, bottom=.19, top=.77, wspace=.35, hspace=.55)
    fig.suptitle("Warm replay    /    One group per task    /    Verification timed separately",
                 x=.04, ha="left", y=.96, fontsize=13, weight="bold")
    for panels, sample in zip(axes, complete):
        runs = {r["backend"]: r for r in sample["runs"]["light"]}
        for ax, (key, scale, title) in zip(panels, metrics):
            values = [runs[k][key] / scale for k in "ABC"]
            bars = ax.barh(list("ABC"), values, height=.55, color=["#51677c", "#a85d24", "#007d78"])
            ax.bar_label(bars, fmt="%.2f", padding=4)
            ax.set(title=title, xlim=(0, max(values) * 1.32))
            ax.invert_yaxis()
            ax.spines[["left", "right", "top", "bottom"]].set_visible(False)
            ax.tick_params(length=0)
            ax.set_xticks([])
        panels[0].set_ylabel(sample["task_id"], labelpad=12)
    fig.text(.04, .06, "A   Upstream          B   Integrated · OverlayBD          C   Integrated · IDAX"
             "          /          Memory measured by cgroup", fontsize=10)
    fig.savefig(path, format="svg", metadata={"Date": None})
    plt.close(fig)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--collect", nargs="+", type=Path, help="private campaign directories after audited replay")
    p.add_argument("--data", type=Path, default=HERE / "examples.json")
    p.add_argument("--plot", type=Path, help="optional SVG output (requires matplotlib)")
    args = p.parse_args()
    if args.collect:
        data = [collect(d) for d in args.collect]
        with args.data.open("x") as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["task", "pair", "metric", "before", "after", "difference", "percent_change"])
    data = json.loads(args.data.read_text())
    for sample in data:
        writer.writerows(differences(sample))
    if args.plot:
        plot(data, args.plot)


if __name__ == "__main__":
    main()
