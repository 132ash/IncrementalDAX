"""Lock the tested recipe before the first timed cell. Run serially, fail closed."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

from evaluation.setup.next_build import BUILD, ROOT, manifest
from .report import validate_cell
from .run import BACKGROUND, CAPS, LABELS, PATHS, controls, fragment
from evaluation.workloads.runner.events import canonical, check


def lockfile(root, final):
    build = manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)
    upstream = manifest.load_manifest(ROOT / "build/fair/upstream/build-manifest.json", "upstream", verify=True)
    # The installed build was recorded before setup moved. Only these unchanged
    # files may change location. Always require the digest in the manifest.
    sources = {}
    for name, digest in build["optimization_inputs"].items():
        path = Path(name)
        if (path.parent == Path("evaluation/optimization/opt19/scripts") and
                path.name in ("build.py", "next_build.py", "next_discard.rs", "next_memory.patch")):
            path = Path("evaluation/setup") / path.name
        check(sha256((ROOT.parent / path).read_bytes()).hexdigest() == digest, "stale build " + name)
        sources[str(path)] = digest
    evaluation = Path(__file__).resolve().parents[1]
    for relative in (
        "checkpoint/run.py", "checkpoint/suite.py", "checkpoint/io_probe.py",
        "setup/next_io.c", "checkpoint/pages.py", "checkpoint/ram.py",
        "workloads/runner/policy.py", "workloads/runner/engine.py", "workloads/runner/host.py",
        "workloads/runner/vm/target.py", "workloads/runner/vm/damon.py", "workloads/runner/backends.py",
        "workloads/runner/vm/ram.py", "workloads/inputs.py", "workloads/runner/ram_verify.py",
        "AgentSandboxBench/scripts/evaluation_runtime.py",
        "AgentSandboxBench/scripts/prepared_image_cache.py",
    ):
        path = evaluation / relative
        sources[str(path.relative_to(ROOT.parent))] = sha256(path.read_bytes()).hexdigest()
    arms = tuple(dict.fromkeys(("A", "M", "C", "W", final)))
    return dict(build_id=build["build_id"], upstream=upstream["build_id"], inputs=sources,
                final=final, background=BACKGROUND,
                graphs={app: fragment(app)["digest"] for app in PATHS},
                caps={app: CAPS[LABELS[app]] for app in PATHS}, wait="recorded", reclaim=False,
                target_sha256=sha256((root / "target.json").read_bytes()).hexdigest(),
                switches={arm: controls("ruff", arm, False) for arm in arms})


def validated(folder, lock):
    tables = defaultdict(list)
    validate_cell(folder, tables)
    receipt, = tables["receipts"]
    check(receipt["build"] == lock["upstream" if receipt["arm"] == "A" else "build_id"], "foreign binary")
    return tables


def run(root, final):
    lock = lockfile(root, final)
    path = root / "locked.json"
    if not path.exists():
        check(not (root / "cost").exists(), "cost already started without recipe")
        required = {"django": ("W", "T", "fault"), "ruff": tuple(dict.fromkeys(("W", "B", final)))}
        for app, trials in required.items():
            for arm in trials:
                validated(root / "diagnostic" / app / arm, lock)
        with path.open("xb") as f:
            f.write(canonical(lock) + b"\n")
    check(json.loads(path.read_bytes()) == lock, "recipe changed after lock")
    for app in PATHS:
        paired = set()
        for arm in lock["switches"]:
            folder = root / "cost" / app / arm
            check(lockfile(root, final) == lock, "changed inputs")
            if not folder.exists():
                subprocess.run([sys.executable, "-Bu", "-m", __package__ + ".run",
                                str(root), "cost", app, arm], check=True)
            row, = validated(folder, lock)["controls"]
            paired.add((row["graph"], row["feedback_sha256"], row["image"]))
            check(len(paired) == 1, "divergent pair")
            print(app, arm, round(row["seconds"], 3), "s", round(row["create_ms"], 2), "ms", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--final", choices=("W", "T", "B", "TB"), default="TB")
    args = parser.parse_args()
    run(args.root.resolve(), args.final)
