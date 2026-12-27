"""Test large base reads on the verified stream guest and readahead VMM."""
from pathlib import Path

from . import combined_build, sparse_build, standard_build, stream_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import DEMAND_BUILD as NAME

PATCH = standard_build.GUEST / "demand.patch"


def sources():
    _, parent, inputs, flags, ancestors = stream_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, demand=True), (parent, *ancestors)


def kernel(work, base):
    # Compile serially with stream in its regenerable objects. The installed
    # stream kernel and file probe are independent copies and remain untouched.
    original = stream_build.PATCH
    combined = work / "demand.patch"
    combined.write_bytes(original.read_bytes() + PATCH.read_bytes())
    try:
        stream_build.PATCH = combined
        stream_build.kernel(work, base)
    finally:
        stream_build.PATCH = original


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
