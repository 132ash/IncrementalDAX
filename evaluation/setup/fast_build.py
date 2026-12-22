"""Build the optional read and restore paths on the locked standard restore install."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import build_hf_zero, host_build, next_build, restore_build, standard_build
from .next_build import ROOT, TARGET, manifest

NAME = "standard-kvm-fast"
BUILD = ROOT / "build" / NAME
BASE = restore_build.BUILD / "integrated"
GUEST_PATCH = standard_build.GUEST / "fast.patch"
VMM_PATCH = standard_build.VMM / "fast.patch"
STREAM_FILES = ("standard_stream.h", "standard_stream.inc")


def sources():
    """Verify the original installations and reconstruct the restore input list."""
    parent = standard_build.parent()
    hints = manifest.load_manifest(standard_build.HINTS / "build-manifest.json", "integrated", verify=True)
    guest, expected = restore_build.sources()
    base = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if (hints["optimization_inputs"] != standard_build.inputs(False)
            or hints["parent_build_id"] != base["parent_build_id"] or base["parent_build_id"] != parent["build_id"]
            or hints["standard_kvm"]["build"] != standard_build.STANDARD_VMM
            or hints["artifacts"]["firecracker"]["sha256"] != guest["artifacts"]["firecracker"]["sha256"]
            or base["standard_kvm"] != dict(guest["standard_kvm"], build=restore_build.NAME,
                                           restore_order="longest", standard_build_id=guest["build_id"])
            or base["artifacts"]["kernel"]["sha256"] != guest["artifacts"]["kernel"]["sha256"]
            or base["optimization_inputs"] != expected):
        raise ValueError("unexpected restore guest, parent or source list")
    for path, info in ((standard_build.HINTS, hints), (BASE, base)):
        if manifest.file_sha256(path / "file_rq.ko") != info["standard_kvm"]["file_rq_sha256"]:
            raise ValueError("changed guest probe")
    paths = [Path(__file__).resolve(), GUEST_PATCH, VMM_PATCH]
    copied = {f"drivers/block/idax/{f}" for f in STREAM_FILES}
    for line in GUEST_PATCH.read_text().splitlines():
        if line.startswith("--- a/"):
            name = line[6:].split("\t", 1)[0]
            if name not in copied:
                paths.append(standard_build.TREE / name)
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in paths}
    return base, expected | extra, (parent, hints, guest)


def kernel(work):
    tree, out = work / "vendor/linux", work / "kernel"
    shutil.copytree(standard_build.TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in STREAM_FILES:
        shutil.copy2(standard_build.GUEST / name, tree / "drivers/block/idax")
    standard_build.apply(tree, standard_build.GUEST / "guest.patch")
    standard_build.apply(tree, GUEST_PATCH)
    out.mkdir()
    config = next_build.GUEST / ".config"
    shutil.copy2(config, out / ".config")
    cmd = ["make", "-s", "-j32", "-C", tree, f"O={out}"]
    for goal in ("olddefconfig", "vmlinux", "modules_prepare"):
        subprocess.run([*cmd, goal], check=True)
    if (out / ".config").read_bytes() != config.read_bytes():
        raise ValueError("guest kernel configuration drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")


def vmm(work, base):
    cache = work / "firecracker-target"
    shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
    env = build_hf_zero.environment(cache, base)
    tree = next_build.prepare_vmm(work, env)
    for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH):
        standard_build.apply(tree, patch)
    shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
    standard_build.apply(tree, VMM_PATCH)
    tests = ["standard_fast", "standard_restore", "standard_prefault", "host_source_policy",
             "held_", "test_discarded", "test_dirty_memory_ranges"]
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


def build():
    BUILD.mkdir(exist_ok=True)
    dest = BUILD / "integrated"
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("keep existing fast installation")
    before = sources()
    base, inputs, _ = before
    with TemporaryDirectory(dir=BUILD) as directory:
        work = Path(directory)
        with ThreadPoolExecutor(max_workers=1) as pool:
            guest = pool.submit(kernel, work)
            vmm(work, base)
            guest.result()
        previous = next_build.BUILD, next_build.GUEST
        try:
            next_build.BUILD, next_build.GUEST = work, work / "kernel"
            next_build.file_rq()
        finally:
            next_build.BUILD, next_build.GUEST = previous
        stage = work / "integrated"
        shutil.copytree(BASE, stage, symlinks=True)
        for key in ("firecracker", "kernel"):
            path = base["artifacts"][key]["path"]
            shutil.copy2(work / path, stage / path)
        probe = work / "file_rq/file_rq.ko"
        probe_sha = manifest.file_sha256(probe)
        shutil.copy2(probe, stage / probe.name)
        artifacts = manifest.artifacts(stage, "integrated")
        changed = {k for k, v in artifacts.items() if v["sha256"] != base["artifacts"][k]["sha256"]}
        if (changed != {"firecracker", "kernel"} or before != sources()
                or manifest.file_sha256(stage / probe.name) != probe_sha):
            raise ValueError("unexpected artifacts or changed inputs")
        info = dict(base, artifacts=artifacts, optimization_inputs=inputs, elf_ids=manifest.elf_ids(stage, artifacts),
                    standard_kvm=dict(base["standard_kvm"], build=NAME, file_rq_sha256=probe_sha,
                                      restore_build_id=base["build_id"], fast_path=True))
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        stage.rename(dest)
    print(NAME, info["build_id"], probe_sha, flush=True)


if __name__ == "__main__":
    build()
