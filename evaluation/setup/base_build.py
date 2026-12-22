"""Build demand readahead for the immutable base of the keyboard installation."""
from pathlib import Path
import shutil
import subprocess

from . import (build_hf_zero, combined_build, fast_build, host_build, keyboard_build,
               next_build, restore_build, sparse_build, standard_build)
from .next_build import ROOT, TARGET, manifest

NAME = "standard-kvm-base"
PATCH = standard_build.VMM / "base.patch"


def sources():
    _, combined, inputs, flags, ancestors = keyboard_build.sources()
    path, keyboard = combined_build.installed(combined, inputs, flags, {"firecracker"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, keyboard, inputs | extra, dict(flags, build=NAME, base=True), (combined, *ancestors)


def vmm(work, base):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH,
                  fast_build.VMM_PATCH, sparse_build.SPARSE_PATCH, sparse_build.AHEAD_PATCH,
                  combined_build.PATCH, keyboard_build.PATCH, PATCH):
        standard_build.apply(tree, patch)
    tests = ["standard_base", "test_i8042_", "standard_words", "standard_ahead", "standard_sparse",
             "standard_fast", "standard_restore", "standard_prefault", "host_source_policy",
             "held_", "test_discarded", "test_dirty_memory_ranges", "test_store_dirty_bitmap"]
    flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
    result = subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *tests],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [line for line in result.stdout.splitlines() if line.endswith(" ... ok")]
    required = [*tests, "test_i8042_boot_identification", "test_i8042_ack_only", "test_i8042_kbd",
                "standard_base::whole_base_only", "standard_base::optional_failure"]
    if any(not any(test in line for line in passed) for test in required):
        raise ValueError("missing VMM test")
    subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"],
                   cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, vmm, {"firecracker"})
