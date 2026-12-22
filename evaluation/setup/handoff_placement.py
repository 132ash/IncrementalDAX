"""Hold the native writer fixed when screening the cold-parent VMM."""
from pathlib import Path
import shutil

from . import combined_build, handoff_build, placement_build, sparse_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-handoff-placement"


def sources():
    _, slim, inputs, flags, _ = handoff_build.sources()
    _, handoff = combined_build.installed(slim, inputs, flags, {"firecracker"})
    path = placement_build.DIRECTORY / "integrated"
    layout = manifest.load_manifest(path / "build-manifest.json", "integrated", verify=True)
    expected = dict(slim["standard_kvm"], build=placement_build.NAME, placement=True)
    if (layout["standard_kvm"] != expected or layout["parent_build_id"] != slim["parent_build_id"]
            or sparse_build.changed(layout["artifacts"], slim) != {"idax-native"}):
        raise ValueError("wrong storage control")
    source = Path(__file__).resolve()
    merged = inputs | layout["optimization_inputs"] | {str(source.relative_to(ROOT.parent)): manifest.file_sha256(source)}
    if not inputs.items() <= merged.items() or any(
            manifest.file_sha256(ROOT.parent / k) != v for k, v in merged.items()):
        raise ValueError("inconsistent sources")
    return path, layout, merged, dict(flags, build=NAME, placement=True), handoff["artifacts"]["firecracker"]


def stage(work, base):
    donor = sources()[-1]
    relative = base["artifacts"]["firecracker"]["path"]
    target = work / relative
    target.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "build" / handoff_build.NAME / "integrated" / donor["path"], target)
    if manifest.file_sha256(target) != donor["sha256"]:
        raise ValueError("different VMM")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, stage, {"firecracker"})
