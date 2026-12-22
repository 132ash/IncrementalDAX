"""Verify the combined installation and stage a new server with RAM readback."""
import os
from pathlib import Path
import shutil
import subprocess

from IDAX_sandbox.scripts import ram_publish
from IDAX_sandbox.scripts.prepare import LOCK, validate_source
from . import build_performance, combined_build, sparse_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-publish"
MODULE = ROOT / "src/agentenv-standard/physical.rs"


def sources():
    _, report, inputs, flags, chain = combined_build.sources()
    path, parent = combined_build.installed(report, inputs, flags, {"firecracker"})
    tree = ROOT / "vendor/agentenv"
    validate_source(tree, dict(LOCK["agentenv"], patch=LOCK["storage_patch"]))
    files = [
        Path(__file__).resolve(), MODULE, Path(build_performance.__file__), build_performance.PATCH,
        ROOT / "scripts/ram_pack.py", ROOT / "scripts/ram_publish.py", ROOT / "scripts/env.sh",
        ROOT / "src/storage/ram_pack.rs", *(ROOT / "src/agentenv").glob("*.rs"),
        *(p for p in tree.rglob("*") if p.is_file() and not {".git", "target"}.intersection(p.parts)),
    ]
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in sorted(files)}
    metadata = dict(flags, build=NAME, publish=True, combined_build_id=parent["build_id"])
    return path, parent, inputs | extra, metadata, (report, *chain)


def prepare(tree):
    build_performance.prepare(tree)
    ram_publish.prepare(tree)
    source = tree / ram_publish.BASE / "ram_publish.rs"
    data = source.read_text()
    start, stop = "struct Chunk {", "#[derive(Default)]\npub(crate) struct PublishStats"
    if data.count(start) != 1 or data.count(stop) != 1 or data.index(start) >= data.index(stop):
        raise ValueError("unexpected RAM publisher")
    prefix = data[:data.index(start)].replace("use tokio::task::JoinHandle;\n", "")
    source.write_text(prefix + 'include!("physical.rs");\n\n' + data[data.index(stop):])
    shutil.copy2(MODULE, source.parent / MODULE.name)


def server(work, _base):
    tree, cache = work / "agentenv", work / "cargo"
    prepare(tree)
    shutil.copytree(ROOT / "build/integrated/cargo", cache, symlinks=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(cache), CARGO_BUILD_JOBS="20")
    args = ["--release", "--locked", "--offline", "-p", "agentenv"]
    tests = ["ram_publish::physical_tests", "ram_publish::tests", "posixfs::artifacts::tests",
             "sandbox::firecracker::broker::tests", "sandbox::firecracker::overlaybd_snapshot::tests"]
    result = subprocess.run(["cargo", "test", *args, "--lib", "--", *tests],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    passed = [line for line in result.stdout.splitlines() if line.endswith(" ... ok")]
    if any(not any(group in line for line in passed) for group in tests):
        raise ValueError("missing server test")
    subprocess.run(["cargo", "build", *args, "--bin", "server"], cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, server, {"server"})
