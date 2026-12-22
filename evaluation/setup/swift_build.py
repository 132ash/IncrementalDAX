"""Combine the validated lean guest and quick local service on tuned."""
from pathlib import Path
import shutil

from . import combined_build, lean_build, quick_build, sparse_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-swift"


def sources():
    _, tuned, inputs, flags, _ = lean_build.sources()
    guest, info = combined_build.installed(
        tuned, inputs, dict(flags, file_rq_sha256=manifest.file_sha256(
            ROOT / "build" / lean_build.NAME / "integrated/file_rq.ko")), {"kernel"})
    _, parent, extra, other, _ = quick_build.sources()
    if parent != tuned or any(extra[key] != inputs[key] for key in inputs.keys() & extra.keys()):
        raise ValueError("different base or inputs")
    server, meta = combined_build.installed(tuned, extra, other, {"server"})
    script = Path(__file__).resolve()
    records = inputs | extra | {str(script.relative_to(ROOT.parent)): manifest.file_sha256(script)}
    return (guest, info, records, dict(info["standard_kvm"], build=NAME, quick=True),
            server / meta["artifacts"]["server"]["path"])


def stage(work, base):
    dest = work / base["artifacts"]["server"]["path"]
    dest.parent.mkdir(parents=True)
    shutil.copy2(sources()[-1], dest)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, stage, {"server"})
