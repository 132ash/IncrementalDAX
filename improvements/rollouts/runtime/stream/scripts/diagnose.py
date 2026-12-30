"""Recheck a diagnostic pair without mixing it into the paired estimates."""
import argparse
from pathlib import Path

from evaluation.workloads.runner.backends import STREAM_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from improvements.rollouts.runtime.readiness.scripts.cold import backing, disk, phases
from improvements.rollouts.runtime.readiness.scripts.firstread import read, rollout
from improvements.rollouts.runtime.readiness.scripts.measure import audit_run
from .matrix import CAPS


def diagnose(root):
    manifest = read(root / "manifest.json")
    graph = "hf-agent-bpo"
    for arm in "SC":
        folder = root / "probe/replay" / graph / arm
        check(backing(folder) == backing(root / "r1/replay" / graph / arm), "changed files in diagnostic")
        check((folder / "disk.json").is_file() and (folder / "diagnose.json").is_file(), "missing trace")
        result = audit_run(folder, manifest, CAPS, expected_build=STREAM_BUILD)
        key = dict(graph=graph, arm="S" if arm == "S" else "I", result_sha256=result["result_sha256"])
        raw = read(folder / "result.json")
        _, requests = disk._read_trace(folder / "disk.json")
        windows = {"start" if e["kind"] == "START" else e["branch_id"]: e for e in raw["events"]
                   if e["kind"] == "START" or e["kind"] == "TOOL" and e["branch_id"].startswith("cut")}
        for row in phases(folder, raw, rollout.rows(folder / "monitor/host-timeseries.jsonl"), key):
            # Count each physical read once by issue time. The time-union
            # columns instead clip in-flight requests to each window.
            event = windows[row["phase"]]
            issued = [(size, service) for start, _, size, _, service in requests
                      if event["start_ns"] <= start < event["end_ns"]]
            slow = [size for size, ns in issued if ns > 5_000_000]
            yield dict(row, issued=len(issued), issued_mib=sum(x for x, _ in issued) / 2**20,
                       slow=len(slow), slow_128k=slow.count(128 * 1024),
                       max_service_ms=max((ns / 1e6 for _, ns in issued), default=None))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    check(not args.output.exists(), "use a fresh output")
    dump(args.output, list(diagnose(args.root)))
