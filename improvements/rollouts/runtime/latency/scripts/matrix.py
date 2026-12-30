"""Cold single-graph repeats of three previously slow EPCC trajectories."""
import argparse
from pathlib import Path

from evaluation.workloads.runner.backends import READAROUND_BUILD, STREAM_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import AGENT_CAPS, AGENT_DIR
from evaluation.workloads.runner.run import check_inputs
from improvements.rollouts.controlled.llm.scripts.matrix import QUIET
from improvements.rollouts.runtime.readiness.scripts.audit import validate_ready
from improvements.rollouts.runtime.readiness.scripts.measure import audit_run, read
from improvements.rollouts.runtime.readiness.scripts.run import ROUNDS, execute

GRAPHS = ("hf-agent-bpo", "c4-agent-bpo", "sqlite-agent-patr")
CAPS = {name: AGENT_CAPS[name] for name in GRAPHS}


def order(rnd):
    for i, graph in enumerate(GRAPHS):
        arms = "SC" if (i + ROUNDS.index(rnd)) % 2 == 0 else "CS"
        for j, arm in enumerate(arms, 1):
            yield f"{rnd}-{2*i+j:02}", graph, arm


def build_name(manifest):
    build = manifest["standard_kvm"]["build"]
    check(build in (STREAM_BUILD, READAROUND_BUILD), "unexpected VMM")
    return build


def validated(batch, graph, arm, manifest):
    ready = validate_ready(batch, manifest, [(graph, arm)], QUIET)
    folder = batch / "replay" / graph / arm
    check(not (folder / "diagnose.json").exists() and not (folder / "disk.json").exists(),
          "no diagnostic instrumentation in cost estimates")
    row = audit_run(folder, manifest, CAPS, expected_build=build_name(manifest))
    result = read(folder / "result.json")
    check(result["rollout_start_monotonic_ns"] > ready["samples"][-1]["ns"], "premature start")
    return ready, row, result


def run(root, rnd):
    check_inputs(AGENT_DIR, AGENT_CAPS)
    manifest = read(root / "manifest.json")
    for name, graph, arm in order(rnd):
        execute(root, name, [(graph, arm)], caps=CAPS, quiet_intervals=QUIET,
                expected_build=build_name(manifest))
        _, row, _ = validated(root / name, graph, arm, manifest)
        print(name, graph, arm, "tool ms", round(row["tool_mean_ms"], 2),
              "wall s", round(row["seconds"], 3), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("action", choices=("run",))
    parser.add_argument("--round", choices=ROUNDS, required=True)
    args = parser.parse_args()
    run(args.root.resolve(strict=True), args.round)
