"""Report smaller free blocks during the existing frozen checkpoint flush."""
from pathlib import Path
import subprocess

from . import combined_build, light_read_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import FREE_REPORT_BUILD as NAME

PATCH = standard_build.GUEST / "free-report.patch"
PARENT = "ab4a3c18d1af73d5c5f7ac9cdd217ea568dfe2eccb47bd0db1ab94beac160549"


def sources():
    _, parent, inputs, flags, ancestors = light_read_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    if base["build_id"] != PARENT:
        raise ValueError("unexpected light reader parent")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, free_report=True), (parent, *ancestors)


def kernel(work, base):
    light_read_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    standard_build.apply(tree, PATCH)
    subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", "vmlinux"], check=True)
    if (manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256
            or manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("changed probe or guest configuration")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
