"""Replace proven RAM ZERO runs before device restore. This variant never touches DAX routing."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from evaluation.setup import (build_hf_zero, combined_build, fast_build, host_build, keyboard_build,
                              next_build, restore_build, sparse_build, standard_build)
from evaluation.setup.next_build import ROOT, TARGET, manifest

NAME = "standard-kvm-holes"
BUILD = ROOT / "build" / NAME
SRC = standard_build.VMM / "holes.rs"
VMM = BUILD / "firecracker"


def edit(path, old, new):
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError("VMM hook drift")
    path.write_text(text.replace(old, new))


def compile_vmm(work, base):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    vmm = tree / "src/vmm/src"
    shutil.copy2(standard_build.VMM / "prefault.rs", vmm / "devices")
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH,
                  fast_build.VMM_PATCH, sparse_build.SPARSE_PATCH, sparse_build.AHEAD_PATCH,
                  combined_build.PATCH, keyboard_build.PATCH):
        standard_build.apply(tree, patch)
    shutil.copy2(SRC, vmm / "vstate")
    with (vmm / "vstate/memory.rs").open("a") as f:
        f.write('\n#[path = "holes.rs"]\npub(crate) mod holes;\n')
    hook = '    let guest_mem = memory::snapshot_file(mem_file, mem_state.regions(), track_dirty_pages)?;'
    edit(vmm / "persist.rs", hook, '''    use std::os::unix::fs::FileTypeExt;
    let block = mem_file.metadata()?.file_type().is_block_device();
''' + hook + '''
    if track_dirty_pages && block {
        memory::holes::restore(&guest_mem)?;
    }''')
    key = '"source_hints": self.source_hints, "stats": self.host_stats.get(),'
    edit(vmm / "devices/idax.rs", key,
         key + '\n                    "anonymous_zero_bytes": crate::vstate::memory::holes::mapped(),')
    flags = ["--locked", "--offline", "--target", TARGET, "-j18"]
    filters = ["holes_tests", "test_snapshot_file", "test_discarded", "test_dirty_memory_ranges",
               "standard_words", "held_", "host_source_policy", "standard_prefault"]
    result = subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *filters],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [s for s in result.stdout.splitlines() if s.endswith(" ... ok")]
    if any(not any(f in s for s in passed) for f in [*filters, "siblings_and_gap", "entire_list"]):
        raise ValueError("VMM unit tests missing")
    subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"], cwd=tree, env=env, check=True)
    shutil.copy2(cache / TARGET / "release/firecracker", VMM)


def compile_part():
    BUILD.mkdir(exist_ok=True)
    if VMM.exists():
        raise FileExistsError(VMM)
    _, parent, *_ = keyboard_build.sources()
    digests = (manifest.file_sha256(SRC), manifest.file_sha256(Path(__file__)))
    with TemporaryDirectory(dir=BUILD) as tmp:
        compile_vmm(Path(tmp), parent)
    if digests != (manifest.file_sha256(SRC), manifest.file_sha256(Path(__file__))):
        raise ValueError("source drift")
    (BUILD / "vmm.inputs").write_text(" ".join((*digests, manifest.file_sha256(VMM))))


if __name__ == "__main__":
    compile_part()
