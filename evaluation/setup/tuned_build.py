"""Compose only verified, individually tested binaries from the same parent."""
from pathlib import Path
import shutil

from . import combined_build, keyboard_build, local_build, publish_build, sparse_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import TUNING, TUNING_COMPONENTS

NAME = "standard-kvm-tuned"


def sources():
    original, report, inputs, flags, _ = combined_build.sources()
    path, base = combined_build.installed(report, inputs, flags, {"firecracker"})
    flags = dict(flags, build=NAME, combined_build_id=base["build_id"])
    parts = {}
    for module in (local_build, keyboard_build, publish_build):
        feature = module.NAME.removeprefix("standard-kvm-")
        key = TUNING_COMPONENTS[feature]
        origin, parent, extra, spec, _ = module.sources()
        if (path != origin or base != parent or spec != dict(flags, build=module.NAME, **{feature: True})
                or any(inputs[k] != extra[k] for k in inputs.keys() & extra.keys())):
            raise ValueError("mismatched component or sources")
        child, record = combined_build.installed(parent, extra, spec, {key})
        parts[key] = child / record["artifacts"][key]["path"]
        inputs.update(extra)
    builder = Path(__file__).resolve()
    inputs[str(builder.relative_to(ROOT.parent))] = manifest.file_sha256(builder)
    features = TUNING["tuned"]
    if set(parts) != {TUNING_COMPONENTS[f] for f in features}:
        raise ValueError("unexpected integration set")
    flags.update(dict.fromkeys(features, True))
    return path, base, inputs, flags, parts


def stage(work, base):
    for key, binary in sources()[-1].items():
        target = work / base["artifacts"][key]["path"]
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(binary, target)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, stage, {TUNING_COMPONENTS[k] for k in TUNING["tuned"]})
