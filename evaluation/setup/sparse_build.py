"""Build one VMM variant on the verified sequential guest and file probe."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import build_hf_zero, fast_build, host_build, next_build, restore_build, sequential_build, standard_build
from .next_build import ROOT, TARGET, manifest

SPARSE = "standard-kvm-sparse"
AHEAD = "standard-kvm-ahead"
SPARSE_PATCH = standard_build.VMM / "sparse.patch"
AHEAD_PATCH = standard_build.VMM / "ahead.patch"


def changed(artifacts, parent):
    return {k for k, v in artifacts.items() if v["sha256"] != parent["artifacts"][k]["sha256"]}


def sources():
    """Reconstruct the sparse input list and verify the entire sequential chain."""
    fast, inputs, ancestors = sequential_build.sources()
    path = sequential_build.BUILD / "integrated"
    base = manifest.load_manifest(path / "build-manifest.json", "integrated", verify=True)
    probe = manifest.file_sha256(path / "file_rq.ko")
    if (base["parent_build_id"] != fast["parent_build_id"] or base["optimization_inputs"] != inputs
            or changed(base["artifacts"], fast) != {"kernel"}
            or base["standard_kvm"] != dict(fast["standard_kvm"], build=sequential_build.NAME,
                                           fast_build_id=fast["build_id"], sequential=True, file_rq_sha256=probe)):
        raise ValueError("unexpected sequential guest, probe, VMM or source list")
    inputs = inputs | {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
                       for p in (Path(__file__).resolve(), SPARSE_PATCH)}
    flags = dict(base["standard_kvm"], build=SPARSE, sequential_build_id=base["build_id"], sparse=True)
    return path, base, inputs, flags, (fast, *ancestors)


def sparse_parent():
    _, base, expected, flags, ancestors = sources()
    path = ROOT / "build" / SPARSE / "integrated"
    sparse = manifest.load_manifest(path / "build-manifest.json", "integrated", verify=True)
    if (sparse["parent_build_id"] != base["parent_build_id"] or sparse["optimization_inputs"] != expected
            or sparse["standard_kvm"] != flags or changed(sparse["artifacts"], base) != {"firecracker"}
            or manifest.file_sha256(path / "file_rq.ko") != flags["file_rq_sha256"]):
        raise ValueError("unexpected sparse guest, probe, VMM or source list")
    return path, sparse, expected, flags, (base, *ancestors)


def ahead_sources():
    path, base, inputs, flags, ancestors = sparse_parent()
    inputs[str(AHEAD_PATCH.relative_to(ROOT.parent))] = manifest.file_sha256(AHEAD_PATCH)
    flags.update(build=AHEAD, sparse_build_id=base["build_id"], ahead=True)
    return path, base, inputs, flags, ancestors


def vmm(work, base, ahead):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH):
        standard_build.apply(tree, patch)
    shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
    standard_build.apply(tree, fast_build.VMM_PATCH)
    standard_build.apply(tree, SPARSE_PATCH)
    tests = ["standard_sparse", "standard_fast", "standard_restore", "standard_prefault", "host_source_policy",
             "held_", "test_discarded", "test_dirty_memory_ranges"]
    if ahead:
        standard_build.apply(tree, AHEAD_PATCH)
        tests.append("standard_ahead")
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


def install(name, lock, compile_variant, replace):
    """Stage a derivative in a private directory and verify the exact changed artifacts."""
    directory = ROOT / "build" / name
    directory.mkdir(exist_ok=True)
    dest = directory / "integrated"
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(f"keep existing {name} installation")
    before = lock()
    path, base, inputs, flags, _ = before
    flags = flags.copy()
    with TemporaryDirectory(dir=directory) as tmp:
        work = Path(tmp)
        compile_variant(work, base)
        stage = work / "integrated"
        shutil.copytree(path, stage, symlinks=True)
        for key in replace:
            relative = base["artifacts"][key]["path"]
            shutil.copy2(work / relative, stage / relative)
        if "kernel" in replace:
            probe = work / "file_rq/file_rq.ko"
            flags["file_rq_sha256"] = manifest.file_sha256(probe)
            shutil.copy2(probe, stage / probe.name)
        artifacts = manifest.artifacts(stage, "integrated")
        if (changed(artifacts, base) != replace or before != lock()
                or manifest.file_sha256(stage / "file_rq.ko") != flags["file_rq_sha256"]):
            raise ValueError("unexpected artifacts or changed inputs")
        info = dict(base, artifacts=artifacts, optimization_inputs=inputs, elf_ids=manifest.elf_ids(stage, artifacts),
                    standard_kvm=flags)
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        stage.rename(dest)
    print(name, info["build_id"], flags["file_rq_sha256"], flush=True)


def build(ahead):
    install(AHEAD if ahead else SPARSE, ahead_sources if ahead else sources,
            lambda work, base: vmm(work, base, ahead), {"firecracker"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=("sparse", "ahead"))
    build(parser.parse_args().variant == "ahead")
