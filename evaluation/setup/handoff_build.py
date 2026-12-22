"""Standard KVM, slim plus first-batch file advice on the cold VM only."""
from pathlib import Path
import shutil
import subprocess

from . import (build_hf_zero, combined_build, fast_build, host_build, keyboard_build, next_build,
               restore_build, slim_build, sparse_build, standard_build)
from .next_build import ROOT, TARGET, manifest

NAME = "standard-kvm-handoff"
ADVICE = standard_build.VMM / "handoff.rs"


def sources():
    _, parent, inputs, flags, _ = slim_build.sources()
    probe = ROOT / "build" / slim_build.NAME / "integrated/file_rq.ko"
    flags = dict(flags, file_rq_sha256=manifest.file_sha256(probe))
    path, info = combined_build.installed(parent, inputs, flags, {"kernel"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), ADVICE)}
    return path, info, inputs | extra, dict(flags, build=NAME, handoff=True), (parent,)


def integrate(tree):
    device = tree / "src/vmm/src/devices/idax.rs"
    source = device.read_text()
    changes = [
        ("struct HostStats {", "struct HostStats {\n    handoff_reads: HandoffReads,"),
        ("    quiesced: bool,", "    cold_parent: bool,\n    quiesced: bool,"),
        ("            quiesced: false,", "            cold_parent: saved.is_none(),\n            quiesced: false,"),
        ("        let ioctl_started = Instant::now();\n        for h in &hints {",
         "        self.read_handoff(&hints);\n        let ioctl_started = Instant::now();\n        for h in &hints {"),
    ]
    for anchor, edit in changes:
        if source.count(anchor) != 1:
            raise ValueError("unexpected handoff insertion point " + anchor)
        source = source.replace(anchor, edit)
    device.write_text(source + '\ninclude!("handoff.rs");\n')
    shutil.copy2(ADVICE, device.parent / "handoff.rs")


def vmm(work, base):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH,
                  fast_build.VMM_PATCH, sparse_build.SPARSE_PATCH, sparse_build.AHEAD_PATCH,
                  combined_build.PATCH, keyboard_build.PATCH):
        standard_build.apply(tree, patch)
    integrate(tree)
    tests = ["standard_handoff", "test_i8042_", "standard_words", "standard_ahead", "standard_sparse",
             "standard_fast", "standard_restore", "standard_prefault", "host_source_policy",
             "held_", "test_discarded", "test_dirty_memory_ranges", "test_store_dirty_bitmap"]
    flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
    result = subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *tests],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [line for line in result.stdout.splitlines() if line.endswith(" ... ok")]
    required = [*tests, "no_gaps_or_retries", "reject_other_sources", "byte_and_call_limits"]
    if any(not any(test in line for line in passed) for test in required):
        raise ValueError("missing VMM test")
    subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"],
                   cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, vmm, {"firecracker"})
