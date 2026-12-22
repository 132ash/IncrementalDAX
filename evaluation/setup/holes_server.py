"""Build the verified quick server with process-local, snapshot-bound ZERO runs."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import combined_build, publish_build, quick_build, standard_build
from .next_build import ROOT, manifest

DIRECTORY = ROOT / "build/standard-kvm-holes"
PART = DIRECTORY / "server-part"
PATCH = quick_build.PATCH.with_name("holes.patch")
MODULE = PATCH.with_suffix(".rs")
SERVER = Path("cargo/release/server")
GROUPS = ["sandbox::envd::tests", "sandbox::firecracker::instance::tests::wait_for_ready",
          "ram_publish::zero_tests", "ram_publish::physical_tests", "ram_publish::tests",
          "posixfs::artifacts::tests", "sandbox::firecracker::broker::tests",
          "sandbox::firecracker::overlaybd_snapshot::tests"]


def inputs():
    return {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
            for p in (Path(__file__).resolve(), PATCH, MODULE)}


def parent():
    _, origin, files, flags, _ = quick_build.sources()
    return combined_build.installed(origin, files, flags, {"server"})[1]


def prepare(tree):
    publish_build.prepare(tree)
    standard_build.apply(tree, quick_build.PATCH)
    standard_build.apply(tree, PATCH)
    shutil.copy2(MODULE, tree / "src/sandbox/firecracker" / MODULE.name)


def compile_server(work):
    tree, cache = work / "agentenv", work / "cargo"
    prepare(tree)
    shutil.copytree(ROOT / "build/integrated/cargo", cache, symlinks=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(cache), CARGO_BUILD_JOBS="18")
    args = ["--release", "--locked", "--offline", "-p", "agentenv"]
    result = subprocess.run(["cargo", "test", *args, "--lib", "--", *GROUPS],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    check_tests(result.stdout)
    subprocess.run(["cargo", "build", *args, "--bin", "server"], cwd=tree, env=env, check=True)


def check_tests(output):
    passed = [ln for ln in output.splitlines() if ln.endswith(" ... ok")]
    if any(not any(test in line for line in passed) for test in (*GROUPS, "only_slot_http_origin")):
        raise ValueError("missing server test")


def descriptor(binary, base):
    return dict(quick_server=base["artifacts"]["server"]["sha256"],
                inputs=inputs(), server=manifest.file_sha256(binary))


def publish(work, base):
    stage = work / "server-part"
    destination = stage / SERVER
    destination.parent.mkdir(parents=True)
    shutil.copy2(work / SERVER, destination)
    data = descriptor(destination, base)
    if data["server"] == data["quick_server"]:
        raise ValueError("unchanged server")
    (stage / "component.json").write_text(json.dumps(data, indent=2) + "\n")
    if PART.exists() or PART.is_symlink():
        raise FileExistsError(PART)
    stage.rename(PART)
    print("ZERO server", data["server"], flush=True)


def stage(work, base):
    if json.loads((PART / "component.json").read_text()) != descriptor(PART / SERVER, base):
        raise ValueError("ZERO server, inputs or parent changed")
    (work / SERVER).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PART / SERVER, work / SERVER)


if __name__ == "__main__":
    DIRECTORY.mkdir(exist_ok=True)
    if PART.exists() or PART.is_symlink():
        raise FileExistsError(PART)
    before = parent(), inputs()
    with TemporaryDirectory(dir=DIRECTORY) as tmp:
        compile_server(Path(tmp))
        if before != (parent(), inputs()):
            raise ValueError("server sources changed")
        publish(Path(tmp), before[0])
