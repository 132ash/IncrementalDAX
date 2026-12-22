"""Combine the verified reporting guest and ahead VMM with word-wise dirty scans."""
from pathlib import Path
import shutil
import subprocess

from . import build_hf_zero, fast_build, host_build, next_build, report_build, restore_build, sparse_build, standard_build
from .next_build import ROOT, TARGET, manifest

NAME = "standard-kvm-combined"
PATCH = standard_build.VMM / "words.patch"


def installed(parent, expected, flags, changed):
    path = ROOT / "build" / flags["build"] / "integrated"
    info = manifest.load_manifest(path / "build-manifest.json", "integrated", verify=True)
    if (info["parent_build_id"] != parent["parent_build_id"] or info["optimization_inputs"] != expected
            or info["standard_kvm"] != flags or sparse_build.changed(info["artifacts"], parent) != changed
            or manifest.file_sha256(path / "file_rq.ko") != flags["file_rq_sha256"]):
        raise ValueError(f"unexpected {path.parent.name} artifacts, probe or inputs")
    return path, info


def sources():
    _, sparse, report_inputs, report_flags, ancestors = report_build.sources()
    path, report = installed(sparse, report_inputs, report_flags, {"kernel"})
    _, parent, ahead_inputs, ahead_flags, chain = sparse_build.ahead_sources()
    if sparse != parent or ancestors != chain:
        raise ValueError("report and ahead must use the same sparse installation")
    _, ahead = installed(sparse, ahead_inputs, ahead_flags, {"firecracker"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in (Path(__file__).resolve(), PATCH)}
    metadata = dict(report_flags, build=NAME, combined=True, ahead=True,
                    ahead_build_id=ahead["build_id"], report_build_id=report["build_id"])
    return path, report, report_inputs | ahead_inputs | extra, metadata, (ahead, sparse, *ancestors)


def vmm(work, base):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH):
        standard_build.apply(tree, patch)
    shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
    for patch in (fast_build.VMM_PATCH, sparse_build.SPARSE_PATCH, sparse_build.AHEAD_PATCH, PATCH):
        standard_build.apply(tree, patch)
    tests = ["standard_words", "standard_ahead", "standard_sparse", "standard_fast", "standard_restore",
             "standard_prefault", "host_source_policy", "held_", "test_discarded", "test_dirty_memory_ranges",
             "test_store_dirty_bitmap"]
    flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
    result = subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *tests],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [line for line in result.stdout.splitlines() if line.endswith(" ... ok")]
    if any(not any(test in line for line in passed) for test in tests):
        raise ValueError("missing VMM test")
    subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"],
                   cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, vmm, {"firecracker"})
