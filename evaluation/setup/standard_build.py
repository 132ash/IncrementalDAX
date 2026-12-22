"""Stage the standard-KVM VMM first, then pair that binary with its own guest."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import build, build_hf_zero, host_build, next_build, version_build
from .next_build import ROOT, TARGET, manifest
from evaluation.workloads.runner.backends import HOST_PARENT, STANDARD_BUILD, STANDARD_VMM

BASE = host_build.BUILD / "integrated"
VMM = ROOT / "src/firecracker-standard"
GUEST = build.DRIVER / "standard-kvm"
TREE = next_build.BUILD / "vendor/linux"
PROBE = next_build.BUILD / "file_rq/file_rq.ko"
PROBE_SHA256 = "14690c3afd86c73e73c6d0da3eb9229987dc285563ec0d6b3bec0798d3013876"
HINTS = ROOT / "build" / STANDARD_VMM / "integrated"


def parent():
    info = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if (info["build_id"] != HOST_PARENT or info["optimization_inputs"] != host_build.inputs()
            or info["parent_build_id"] != version_build.parent()["build_id"]):
        raise ValueError("unexpected host baseline or stale VMM inputs")
    return info


def inputs(full):
    paths = [Path(__file__).resolve(), VMM / "prefault.patch", VMM / "prefault.rs"]
    records = host_build.inputs()
    if full:
        patch = GUEST / "guest.patch"
        paths.extend([patch, GUEST / "standard_stream.h", GUEST / "standard_stream.inc",
                      next_build.GUEST / ".config"])
        paths.extend(TREE / line[6:] for line in patch.read_text().splitlines() if line.startswith("--- a/"))
        paths.extend(build.HERE.parent / "checkpoint/probes" / name
                     for name in ("probe.c", "ownership.h", "writeback.h"))
        records.update(build.inputs())
        if build.inputs() != json.loads((next_build.GUEST / "inputs.json").read_bytes()):
            raise ValueError("stale opt19-next guest sources")
    return records | {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in paths}


def apply(tree, patch):
    subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", patch],
                   cwd=tree, check=True)


def vmm(work, info):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, info)
    tree = next_build.prepare_vmm(work, env)
    apply(tree, host_build.PATCH)
    apply(tree, VMM / "prefault.patch")
    shutil.copy2(VMM / "prefault.rs", tree / "src/vmm/src/devices")
    flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
    tests = ["host_source_policy", "standard_prefault", "held_", "test_discarded", "test_dirty_memory_ranges"]
    output = subprocess.check_output(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *tests],
                                     cwd=tree, env=env, text=True)
    print(output, flush=True)
    if any(not any(test in line and line.endswith(" ... ok") for line in output.splitlines()) for test in tests):
        raise ValueError("missing VMM test")
    subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"], cwd=tree, env=env, check=True)


def guest(work):
    tree, out = work / "vendor/linux", work / "kernel"
    shutil.copytree(TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in ("standard_stream.h", "standard_stream.inc"):
        shutil.copy2(GUEST / name, tree / "drivers/block/idax")
    apply(tree, GUEST / "guest.patch")
    out.mkdir()
    config = next_build.GUEST / ".config"
    shutil.copy2(config, out / ".config")
    cmd = ["make", "-s", "-j32", "-C", tree, f"O={out}"]
    for goal in ("olddefconfig", "vmlinux", "modules_prepare"):
        subprocess.run([*cmd, goal], check=True)
    if (out / ".config").read_bytes() != config.read_bytes():
        raise ValueError("guest kernel configuration drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    previous = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = work, out
        next_build.file_rq()
    finally:
        next_build.BUILD, next_build.GUEST = previous


def install(full):
    name = STANDARD_BUILD if full else STANDARD_VMM
    dest = ROOT / "build" / name
    dest.mkdir(exist_ok=True)
    if (dest / "integrated").exists():
        raise FileExistsError("keep existing standard-KVM installation")
    info = parent()
    before = inputs(full)
    binary = info["artifacts"]["firecracker"]["path"]
    with TemporaryDirectory(dir=dest) as directory:
        work = Path(directory)
        if full:
            first = manifest.load_manifest(HINTS / "build-manifest.json", "integrated", verify=True)
            if (first.get("standard_kvm", {}).get("build") != STANDARD_VMM
                    or first.get("parent_build_id") != HOST_PARENT or first["optimization_inputs"] != inputs(False)):
                raise ValueError("changed VMM since the hints trial")
            guest(work)
            vmm_path = HINTS / binary
            module = work / "file_rq/file_rq.ko"
        else:
            if manifest.file_sha256(PROBE) != PROBE_SHA256:
                raise ValueError("use the locked B file probe")
            vmm(work, info)
            vmm_path, module = work / binary, PROBE
        stage = work / "integrated"
        shutil.copytree(BASE, stage, symlinks=True)
        shutil.copy2(vmm_path, stage / binary)
        shutil.copy2(module, stage / "file_rq.ko")
        if full:
            shutil.copy2(work / "kernel/vmlinux", stage / "kernel/vmlinux")
        artifacts = manifest.artifacts(stage, "integrated")
        changed = {k for k, v in artifacts.items() if v["sha256"] != info["artifacts"][k]["sha256"]}
        probe_sha = manifest.file_sha256(stage / "file_rq.ko")
        if (changed != ({"kernel", "firecracker"} if full else {"firecracker"})
                or (full and artifacts["firecracker"]["sha256"] != first["artifacts"]["firecracker"]["sha256"])
                or (not full and probe_sha != PROBE_SHA256) or inputs(full) != before or info != parent()):
            raise ValueError("unexpected artifact or inputs changed during build")
        info.update(parent_build_id=HOST_PARENT, artifacts=artifacts, optimization_inputs=before,
                    elf_ids=manifest.elf_ids(stage, artifacts),
                    standard_kvm=dict(build=name, file_rq_sha256=probe_sha))
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        stage.rename(dest / "integrated")
    print(name, info["build_id"], probe_sha, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("vmm", "guest"))
    install(parser.parse_args().stage == "guest")
