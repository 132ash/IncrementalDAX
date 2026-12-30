"""Isolate post-read reclamation on top of the verified DAX readahead guest."""
from pathlib import Path
import subprocess

from . import combined_build, dax_readahead_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import DAX_SCAN_BUILD as NAME

PATCH = standard_build.GUEST / "dax-scan.patch"
PARENT = "755ebc3ae7865aff599cb193111f9c1593ac26e7d08f41ae92b8215b03f5bfdd"


def sources():
    _, parent, inputs, flags, ancestors = dax_readahead_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    if base["build_id"] != PARENT:
        raise ValueError("unexpected readahead parent")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, dax_scan=True), (parent, *ancestors)


def kernel(work, base):
    dax_readahead_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    standard_build.apply(tree, PATCH)
    subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", "vmlinux"], check=True)
    if (manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]
            or manifest.file_sha256(out / ".config") != dax_readahead_build.slim_build.CONFIG_SHA256):
        raise ValueError("changed probe or guest configuration")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
