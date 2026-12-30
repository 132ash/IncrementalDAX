"""Keep live fragment reporting at the native page reporting delay."""
from pathlib import Path
import subprocess

from . import combined_build, live_report_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import BATCHED_REPORT_BUILD as NAME

PATCH = standard_build.GUEST / "batched-report.patch"
PARENT = "a8aef43803b80cfb07cbb440c14a73cc83b9b7415f0829198aaa919e25b120ec"


def sources():
    _, parent, inputs, flags, ancestors = live_report_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    if base["build_id"] != PARENT:
        raise ValueError("unexpected live report parent")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, batched_report=True), (parent, *ancestors)


def kernel(work, base):
    live_report_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    standard_build.apply(tree, PATCH)
    subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", "vmlinux"], check=True)
    if (manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256
            or manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("changed probe or guest configuration")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
