"""Build a separate stream guest while retaining the verified readahead VMM."""
from pathlib import Path

from . import combined_build, firstread_build, readahead_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import STREAM_BUILD as NAME

PATCH = standard_build.GUEST / "stream.patch"
OBJECTS = ROOT / "build" / NAME / "objects"


def sources():
    _, parent, inputs, flags, ancestors = readahead_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"firecracker"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, stream=True), (parent, *ancestors)


def kernel(work, base):
    # Keep the parent's locked builder and object directory intact. Each staging
    # starts from the indexed driver, even on an incremental kernel build.
    original, objects = firstread_build.PATCH, firstread_build.OBJECTS
    combined = work / "stream.patch"
    combined.write_bytes(original.read_bytes() + PATCH.read_bytes())
    try:
        firstread_build.PATCH, firstread_build.OBJECTS = combined, OBJECTS
        firstread_build.kernel(work, base)
    finally:
        firstread_build.PATCH, firstread_build.OBJECTS = original, objects


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
