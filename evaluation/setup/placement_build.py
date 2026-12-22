"""Install only the independently tested Hybrid allocator on the slim guest."""
import json
from pathlib import Path
import shutil

from . import combined_build, placement_native, slim_build, sparse_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-placement"
DIRECTORY = ROOT / "build" / NAME


def sources():
    _, parent, inputs, flags, _ = slim_build.sources()
    module = ROOT / "build" / slim_build.NAME / "integrated/file_rq.ko"
    flags = dict(flags, file_rq_sha256=manifest.file_sha256(module))
    path, info = combined_build.installed(parent, inputs, flags, {"kernel"})
    records = placement_native.sources()
    if (json.loads((DIRECTORY / "native-inputs.json").read_bytes()) != records or
            any(records[k] != inputs[k] for k in inputs.keys() & records.keys())):
        raise ValueError("inconsistent storage inputs")
    script = Path(__file__).resolve()
    records[str(script.relative_to(ROOT.parent))] = manifest.file_sha256(script)
    binary = DIRECTORY / info["artifacts"]["idax-native"]["path"]
    return (path, info, inputs | records, dict(flags, build=NAME, placement=True),
            manifest.file_sha256(binary))


def stage(work, base):
    relative = base["artifacts"]["idax-native"]["path"]
    (work / relative).parent.mkdir(parents=True)
    shutil.copy2(DIRECTORY / relative, work / relative)
    if manifest.file_sha256(work / relative) != sources()[-1]:
        raise ValueError("changed native service during installation")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, stage, {"idax-native"})
