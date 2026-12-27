"""Keep firstread's buffered read batching and restore indexed mmap advice."""
from pathlib import Path

from . import combined_build, firstread_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import BULK_BUILD as NAME

PATCH = standard_build.GUEST / "bulk.patch"


def sources():
    _, indexed, inputs, flags, _ = firstread_build.sources()
    path, base = combined_build.installed(indexed, inputs, flags, {"kernel"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, bulk=True), (indexed,)


def kernel(work, base):
    # The parent stages a fresh indexed driver on every invocation, including
    # when it reuses its private objects. Only the staged patch is different.
    original = firstread_build.PATCH
    combined = work / "bulk.patch"
    combined.write_bytes(original.read_bytes() + PATCH.read_bytes())
    try:
        firstread_build.PATCH = combined
        firstread_build.kernel(work, base)
    finally:
        firstread_build.PATCH = original


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
