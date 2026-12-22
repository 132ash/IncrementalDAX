"""Build a tuned server with an explicit bootstrap transport for envd slot HTTP."""
import os
from pathlib import Path
import shutil
import subprocess

from . import combined_build, publish_build, sparse_build, standard_build, tuned_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-quick"
PATCH = ROOT / "src/agentenv-standard/quick.patch"


def sources():
    _, base, inputs, flags, parts = tuned_build.sources()
    path, parent = combined_build.installed(base, inputs, flags, set(parts))
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, parent, inputs | extra, dict(flags, build=NAME, quick=True), (base,)


def server(work, _parent):
    tree, cache = work / "agentenv", work / "cargo"
    publish_build.prepare(tree)
    standard_build.apply(tree, PATCH)
    shutil.copytree(ROOT / "build/integrated/cargo", cache, symlinks=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(cache), CARGO_BUILD_JOBS="24")
    args = ["--release", "--locked", "--offline", "-p", "agentenv"]
    groups = ["sandbox::envd::tests", "sandbox::firecracker::instance::tests::wait_for_ready",
              "ram_publish::physical_tests", "ram_publish::tests", "posixfs::artifacts::tests",
              "sandbox::firecracker::broker::tests", "sandbox::firecracker::overlaybd_snapshot::tests"]
    result = subprocess.run(["cargo", "test", *args, "--lib", "--", *groups],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [ln for ln in result.stdout.splitlines() if ln.endswith(" ... ok")]
    if any(not any(test in line for line in passed) for test in (*groups, "only_slot_http_origin")):
        raise ValueError("missing server test")
    subprocess.run(["cargo", "build", *args, "--bin", "server"], cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, server, {"server"})
