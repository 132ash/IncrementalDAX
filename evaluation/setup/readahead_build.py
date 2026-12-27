"""Combine firstread with demand readahead on the immutable base mapping."""
from pathlib import Path
import shutil
import subprocess

from . import (base_build, build_hf_zero, combined_build, fast_build, firstread_build,
               handoff_build, host_build, keyboard_build, next_build, restore_build,
               sparse_build, standard_build)
from .next_build import ROOT, TARGET, manifest
from evaluation.workloads.runner.backends import READAHEAD_BUILD as NAME


def sources():
    _, indexed, inputs, flags, _ = firstread_build.sources()
    path, base = combined_build.installed(indexed, inputs, flags, {"kernel"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), base_build.PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, base=True), (indexed,)


def vmm(work, base):
    # Reproduce the locked handoff VMM, adding the existing base patch before
    # the handoff hook. The earlier build scripts are inputs of installed guests.
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH,
                  fast_build.VMM_PATCH, sparse_build.SPARSE_PATCH, sparse_build.AHEAD_PATCH,
                  combined_build.PATCH, keyboard_build.PATCH, base_build.PATCH):
        standard_build.apply(tree, patch)
    handoff_build.integrate(tree)
    tests = ["standard_base", "standard_handoff", "test_i8042_", "standard_words", "standard_ahead",
             "standard_sparse", "standard_fast", "standard_restore", "standard_prefault",
             "host_source_policy", "held_", "test_discarded", "test_dirty_memory_ranges",
             "test_store_dirty_bitmap"]
    flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
    result = subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *tests],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [line for line in result.stdout.splitlines() if line.endswith(" ... ok")]
    required = [*tests, "whole_base_only", "optional_failure", "no_gaps_or_retries",
                "reject_other_sources", "byte_and_call_limits"]
    if any(not any(test in line for line in passed) for test in required):
        raise ValueError("missing VMM test")
    subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"],
                   cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, vmm, {"firecracker"})
