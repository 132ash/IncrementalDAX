"""Control for shared-reads with only Linux automatic readahead restored."""
from pathlib import Path
import shutil
import subprocess

from . import combined_build, shared_reads_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import NATIVE_RA_BUILD as NAME

PARENT = "4612e8e282c3f6dad43017933b91b6692ace4c93fb831d318304ea8e36545d6e"
ORIGINAL = standard_build.TREE / "mm/readahead.c"
ORIGINAL_SHA256 = "175dd500106cd731768897b9bffd3399c519b481921e40ca7e4ce58868ebb851"


def sources():
    _, parent, inputs, flags, ancestors = shared_reads_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    if base["build_id"] != PARENT or manifest.file_sha256(ORIGINAL) != ORIGINAL_SHA256:
        raise ValueError("unexpected shared reader or Linux readahead source")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), ORIGINAL)}
    return path, base, inputs | extra, dict(flags, build=NAME, native_ra=True), (parent, *ancestors)


def kernel(work, base):
    shared_reads_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    # Keep the shared splice reader, read/fault activation and explicit
    # WILLNEED handling. Only undo the two generic readahead early returns.
    source = tree / "mm/readahead.c"
    if source.read_text().count("if (idax_shared_reader(mapping))") != 2:
        raise ValueError("unexpected parent readahead guards")
    shutil.copyfile(ORIGINAL, source)
    subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", "vmlinux"], check=True)
    if (manifest.file_sha256(source) != ORIGINAL_SHA256
            or manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256
            or manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("automatic readahead control drift")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
