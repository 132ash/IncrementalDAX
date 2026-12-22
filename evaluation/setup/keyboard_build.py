"""Build the cold-boot PS/2 identification variant of the combined installation."""
from pathlib import Path
import shutil
import subprocess

from . import (build_hf_zero, combined_build, fast_build, host_build, next_build,
               restore_build, sparse_build, standard_build)
from .next_build import ROOT, TARGET, manifest

NAME = "standard-kvm-keyboard"
PATCH = standard_build.VMM / "keyboard.patch"


def sources():
    _, report, inputs, flags, ancestors = combined_build.sources()
    path, combined = combined_build.installed(report, inputs, flags, {"firecracker"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    metadata = dict(flags, build=NAME, combined_build_id=combined["build_id"], keyboard=True)
    return path, combined, inputs | extra, metadata, (report, *ancestors)


def vmm(work, base):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH,
                  fast_build.VMM_PATCH, sparse_build.SPARSE_PATCH, sparse_build.AHEAD_PATCH,
                  combined_build.PATCH, PATCH):
        standard_build.apply(tree, patch)
    tests = ["test_i8042_", "standard_words", "standard_ahead", "standard_sparse", "standard_fast",
             "standard_restore", "standard_prefault", "host_source_policy", "held_", "test_discarded",
             "test_dirty_memory_ranges", "test_store_dirty_bitmap"]
    flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
    result = subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *tests],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [line for line in result.stdout.splitlines() if line.endswith(" ... ok")]
    required = [*tests, "test_i8042_boot_identification", "test_i8042_ack_only", "test_i8042_kbd"]
    if any(not any(test in line for line in passed) for test in required):
        raise ValueError("missing VMM test")
    subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"],
                   cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, vmm, {"firecracker"})
