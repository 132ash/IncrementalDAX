"""Handoff plus earlier layer writeback and buffered broker metadata."""
import os
from pathlib import Path
import shutil
import subprocess

from . import combined_build, handoff_build, publish_build, quick_build, sparse_build, standard_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-wake"
PATCH = ROOT / "src/agentenv-standard/wake.patch"


def sources():
    _, slim, inputs, flags, _ = handoff_build.sources()
    path, base = combined_build.installed(slim, inputs, flags, {"firecracker"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, wake=True), (slim,)


def server(work, _parent):
    tree, cache = work / "agentenv", work / "cargo"
    publish_build.prepare(tree)
    for patch in (quick_build.PATCH, PATCH):
        standard_build.apply(tree, patch)
    shutil.copytree(ROOT / "build/integrated/cargo", cache, symlinks=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(cache), CARGO_BUILD_JOBS="20")
    args = ["--release", "--locked", "--offline", "-p", "agentenv"]
    tests = ["sandbox::firecracker::broker::tests", "sandbox::envd::tests",
             "sandbox::firecracker::overlaybd_snapshot::tests", "ram_publish::physical_tests",
             "ram_publish::tests", "posixfs::artifacts::tests"]
    result = subprocess.run(["cargo", "test", *args, "--lib", "--", *tests], cwd=tree, env=env,
                            text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [s for s in result.stdout.splitlines() if s.endswith(" ... ok")]
    if any(not any(t in s for s in passed) for t in (*tests, "wake_keeps_sealed_layers")):
        raise ValueError("missing broker tests")
    subprocess.run(["cargo", "build", *args, "--bin", "server"], cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, server, {"server"})
