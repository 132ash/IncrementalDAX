"""Opt-in shared reader with native readahead and sealed EOF reads."""
from pathlib import Path
import subprocess

from . import combined_build, native_ra_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import LIGHT_READ_BUILD as NAME

PATCH = standard_build.GUEST / "light-read.patch"
PARENT = "6cbe5a60d430a7ee4dadef84c71bbfe34cdbfaaf500983634e6ee3feac2fe3cb"


def sources():
    _, parent, inputs, flags, ancestors = native_ra_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    if base["build_id"] != PARENT:
        raise ValueError("unexpected native readahead parent")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, light_read=True), (parent, *ancestors)


def kernel(work, base):
    native_ra_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    standard_build.apply(tree, PATCH)
    subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", "vmlinux"], check=True)
    if (manifest.file_sha256(tree / "mm/readahead.c") != native_ra_build.ORIGINAL_SHA256
            or manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256
            or manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("changed automatic readahead, probe or guest configuration")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
