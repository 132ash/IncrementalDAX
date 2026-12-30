"""Four additional order-balanced BPO pairs on stream, kept out of the main matrix."""
import argparse
from pathlib import Path

from evaluation.workloads.runner.backends import STREAM_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from improvements.rollouts.controlled.llm.scripts.matrix import QUIET, phase_rows
from improvements.rollouts.runtime.readiness.scripts.audit import validate_ready
from improvements.rollouts.runtime.readiness.scripts.cold import backing
from improvements.rollouts.runtime.readiness.scripts.firstread import read, rollout
from improvements.rollouts.runtime.readiness.scripts.measure import audit_run
from improvements.rollouts.runtime.readiness.scripts.run import execute
from .matrix import CAPS

GRAPH = "hf-agent-bpo"
ORDERS = {f"check{i}": [(GRAPH, a) for a in arms]
          for i, arms in enumerate(("SC", "CS", "CS", "SC"), 1)}


def audit(root, original=None):
    manifest = read(root / "manifest.json")
    seed = root / "seed"
    records = []
    images = {}
    primary = original or root
    check(manifest == read(primary / "manifest.json"), "changed installation")
    previous = 0
    for name, order in ORDERS.items():
        ready = validate_ready(root / name, manifest, order, QUIET)
        check(ready["samples"][0]["ns"] > previous, "overlapping rechecks")
        check(read(root / name / "target.json") == dict(read(seed / "target.json"),
              repeat_of=str(seed), runtime_root=str(root / name / "runtime")), "changed target")
        for pos, (graph, arm) in enumerate(order, 1):
            folder = root / name / "replay" / graph / arm
            image = backing(folder)
            check(images.setdefault(arm, image) == image, "image changed across pairs")
            reference = backing(primary / "r1/replay" / graph / arm)
            if original:
                check(image[0] == reference[0] and image[1] != reference[1]
                      and sorted(f[2] for f in image[2]) == sorted(f[2] for f in reference[2])
                      and {x[:2] for x in image[2]}.isdisjoint(x[:2] for x in reference[2]),
                      "expected independently prepared backing for the same image")
            else:
                check(image == reference, "different image")
            result = read(folder / "result.json")
            row = audit_run(folder, manifest, CAPS, expected_build=STREAM_BUILD)
            check(result["rollout_start_monotonic_ns"] > max(previous, ready["samples"][-1]["ns"]),
                  "order drift")
            previous = result["rollout_start_monotonic_ns"] + result["elapsed_ns"]
            samples = rollout.rows(folder / "monitor/host-timeseries.jsonl")
            second, = (p for p in phase_rows(folder, result, samples, {}) if p["phase"] == "cut1")
            keys = ("peak_gib", "avg_gib", "gib_s", "tool_mean_ms", "child_ms", "seconds", "prefix_tool_s",
                    "read_hint_requests", "read_hint_ms", "digest", "build", "result_sha256")
            records.append(dict(graph=graph, round=name, position=pos, arm="I" if arm == "C" else arm,
                                cut1_s=second["seconds"], cut1_io_s=second.get("io_some_s"),
                                **{k: row[k] for k in keys}))
    check(images["S"][2] == images["C"][2], "inconsistent backing within pair")
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--independent-of", type=Path, help="path to the original stream batch")
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if args.audit:
        check(not args.audit.exists(), "select a new destination")
        dump(args.audit, audit(root, args.independent_of))
    else:
        caps = {GRAPH: CAPS[GRAPH]} if args.independent_of else CAPS
        for name, order in ORDERS.items():
            execute(root, name, order, caps=caps, quiet_intervals=QUIET, expected_build=STREAM_BUILD)
