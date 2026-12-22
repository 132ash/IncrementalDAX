"""Guest boot and scheduling experiment on the verified swift installation."""
from pathlib import Path
import shutil
import subprocess

from . import combined_build, fast_build, lean_build, next_build, quick_build, report_build
from . import sequential_build, sparse_build, standard_build, swift_build, tuned_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-slim"
CONFIG_SHA256 = "6c3f46f6f80b830c6d32e79b18cc79d3a1b76be3b1ae65a5dc0762f39941340b"


def sources():
    def installed(name):
        path = ROOT / "build" / name / "integrated"
        return manifest.load_manifest(path / "build-manifest.json", "integrated", verify=True)

    tuned = installed(tuned_build.NAME)
    lean, quick = installed(lean_build.NAME), installed(quick_build.NAME)
    for key, variant, part in (("lean", lean, "kernel"), ("quick", quick, "server")):
        flags = dict(tuned["standard_kvm"], build="standard-kvm-" + key, **{key: True})
        if key == "lean":
            flags["file_rq_sha256"] = manifest.file_sha256(
                ROOT / "build" / lean_build.NAME / "integrated/file_rq.ko")
        if (variant["standard_kvm"] != flags or variant["parent_build_id"] != tuned["parent_build_id"]
                or sparse_build.changed(variant["artifacts"], tuned) != {part}
                or not tuned["optimization_inputs"].items() <= variant["optimization_inputs"].items()):
            raise ValueError("unexpected swift component " + key)
    swift = Path(swift_build.__file__).resolve()
    inputs = (lean["optimization_inputs"] | quick["optimization_inputs"]
              | {str(swift.relative_to(ROOT.parent)): manifest.file_sha256(swift)})
    if (not lean["optimization_inputs"].items() <= inputs.items()
            or any(manifest.file_sha256(ROOT.parent / key) != digest for key, digest in inputs.items())):
        raise ValueError("swift source drift")
    flags = dict(lean["standard_kvm"], build=swift_build.NAME, quick=True)
    path, base = combined_build.installed(lean, inputs, flags, {"server"})
    if base["artifacts"]["server"]["sha256"] != quick["artifacts"]["server"]["sha256"]:
        raise ValueError("wrong swift server")
    script = Path(__file__).resolve()
    inputs[str(script.relative_to(ROOT.parent))] = manifest.file_sha256(script)
    return path, base, inputs, dict(flags, build=NAME, slim=True), (lean, quick)


def kernel(work, _base):
    tree, out = work / "vendor/linux", work / "kernel"
    shutil.copytree(standard_build.TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in fast_build.STREAM_FILES:
        shutil.copy2(standard_build.GUEST / name, tree / "drivers/block/idax")
    for patch in (standard_build.GUEST / "guest.patch", fast_build.GUEST_PATCH,
                  sequential_build.PATCH, report_build.PATCH):
        standard_build.apply(tree, patch)
    if lean_build.configure(tree, out) != lean_build.CONFIG_SHA256:
        raise ValueError("lean guest config drift")
    config = out / ".config"
    subprocess.run([tree / "scripts/config", "--file", config, "--enable", "DEFERRED_STRUCT_PAGE_INIT",
                    "--disable", "HZ_1000", "--enable", "HZ_250", "--set-val", "CONSOLE_LOGLEVEL_DEFAULT", "4"],
                   check=True)
    for goal in ("olddefconfig", "vmlinux", "modules_prepare"):
        subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", goal], check=True)
        if manifest.file_sha256(config) != CONFIG_SHA256:
            raise ValueError("slim guest config drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    previous = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = work, out
        next_build.file_rq()
    finally:
        next_build.BUILD, next_build.GUEST = previous


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
