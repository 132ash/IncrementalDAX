"""Apply sequential fault readahead only to the immutable base of the stream VMM."""
from pathlib import Path

from . import base_build, combined_build, readahead_build, sparse_build, standard_build, stream_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import READAROUND_BUILD as NAME

PATCH = standard_build.VMM / "readaround.patch"


def sources():
    _, parent, inputs, flags, ancestors = stream_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, readaround=True), (parent, *ancestors)


def vmm(work, base):
    # Reuse the parent's exact VMM patch order and mandatory tests. Keep
    # its locked input files intact, including the original base mapping.
    original = base_build.PATCH
    combined = work / "readaround.patch"
    combined.write_bytes(original.read_bytes() + PATCH.read_bytes())
    try:
        base_build.PATCH = combined
        readahead_build.vmm(work, base)
    finally:
        base_build.PATCH = original


if __name__ == "__main__":
    sparse_build.install(NAME, sources, vmm, {"firecracker"})
