"""Pinned test1 inputs and one cold-start image set for the mixed workload."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import time
from urllib.request import Request, urlopen

from evaluation.setup.experiment import prepare
from evaluation.workloads.common.graphs import corpus
from evaluation.workloads.common.replay import bpo
from evaluation.workloads.runner import evidence
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, DEFAULT_IDAX, ablation_policy, get_profile
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.runtime import load_asb_runtime, resolve_target
from evaluation.workloads.tasks.cython import functions
from evaluation.workloads.tasks.xarray import pipeline

ROOT = Path(__file__).resolve().parents[3]
TEST = ROOT / "evaluation/test2"
MIX = ("c4-tvcache", "maven-patr", "cython-bpo", "xarray-bpo")
CPUS = tuple(range(0, 64, 2))
ARMS = dict(A="A", S="S", I="C")
BUILDS = dict(A=evidence.BUILDS["A"], S=bpo.BUILD_ID, I=bpo.BUILD_ID)
CAP = 32
GIB = 2**30
runtime = load_asb_runtime()


def graphs():
    selected = {}
    for key in MIX:
        name, strategy = key.split("-")
        info = corpus.verify(name, strategy=strategy)
        path = corpus.execution(name) / "frozen" / (info["graph"] + ".json")
        graph = read_graph(path)
        check(graph["digest"] == info["digest"] and graph["input"]["spec"]["image"]["digest"] == info["image"]
              and graph["input"]["spec"]["memory_mib"] == 4096 and graph["input"]["spec"]["vcpu"] == 1,
              "different graph or image")
        selected[key] = graph
    return selected


def reader_inputs(folder, graph):
    # Keep the per-graph comparison rules. They never supply the mixed group's limit.
    if graph["digest"] == functions.REVISED:
        src = corpus.origins("cython")[1]
        for name in ("functions.json", "test-summary.json"):
            shutil.copyfile(src / name, folder / name)
    if graph["digest"] == pipeline.REVISED:
        src = corpus.origins("xarray")[1] / "asi.json"
        shutil.copyfile(src, folder / "asi.json")


def capacity(base):
    free = shutil.disk_usage(base).free
    check(base.stat().st_dev != Path("/var").stat().st_dev and free >= 100 * GIB,
          f"need an independent volume with 100 GiB free, have {free/GIB:.1f} GiB")
    return free


def check_host():
    check(os.sched_getaffinity(0) == set(CPUS), "wrong CPU binding")
    topology = Path("/sys/devices/system/cpu")
    cores = {((topology / f"cpu{i}/topology/core_id").read_text(), (topology / f"cpu{i}/node0").is_dir())
             for i in CPUS}
    check(len(cores) == 32 and all(local for _, local in cores), "need NUMA 0 physical cores")
    policy = subprocess.check_output(["numactl", "--show"], text=True)
    check(any(line.split() == ["membind:", "0"] for line in policy.splitlines()), "wrong memory policy")


def settings(base, system):
    backend = BRANCH_VARIANTS[ARMS[system]]
    opts = dict(optimization_build="opt19-next", replay_vcpus=1, replay_guest_mib=4096) if system == "A" else DEFAULT_IDAX
    target = resolve_target(backend, dict(
        regctl_config=str(ROOT / "IDAX_sandbox/runtime/regctl.json"),
        image_cache_root=str(base / "prepared-caches"), runtime_root=str(base / "runtime"),
        persistent_shell=True, memory_mib=4096, require_prepared=True, branching_zero=True,
        **ablation_policy(backend, fair=True), **opts))
    profile = get_profile(backend, fair=True)
    runtime.validate_profile(profile, target)
    check(target["build_id"] == BUILDS[system] and not profile["ksm"], "unexpected build or KSM")
    return target, profile, runtime.load_kernel_profile(target["kernel_profile"])


@contextmanager
def registry(base, selected):
    """Serve both existing stores read-only, without modifying the original registry."""
    stores = (ROOT / "IDAX_sandbox/runtime/registry", Path("/data/idax-bpo-review-h21HqLnu/newregistry"))
    path = base / "registry"
    path.mkdir()
    mounted = container = None
    try:
        subprocess.run(["mount", "-t", "overlay", "overlay", "-o", "ro,lowerdir=" + ":".join(map(str, stores)),
                        path], check=True)
        mounted = True
        container = subprocess.check_output(
            ["docker", "run", "-d", "--pull=never", "-p", "127.0.0.1:15000:5000",
             "--name", base.name + "-registry", "-v", f"{path}:/var/lib/registry:ro", "registry:2"],
            text=True).strip()
        for graph in selected.values():
            image = graph["input"]["spec"]["image"]
            host, ref = image["reference"].split("/", 1)
            name, digest = ref.split("@")
            check(host == "localhost:15000" and digest == image["digest"], "expected local registry")
            req = Request(f"http://{host}/v2/{name}/manifests/{digest}", method="HEAD",
                          headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json"})
            for attempt in range(20):
                try:
                    with urlopen(req, timeout=3) as response:
                        check(response.headers["Docker-Content-Digest"] == digest, "different manifest")
                    break
                except OSError:
                    if attempt == 19:
                        raise
                    time.sleep(.2)
        yield
    finally:
        try:
            if container:
                subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)
        finally:
            if mounted:
                subprocess.run(["umount", path], check=True)
            path.rmdir()


async def images(base, selected, system, *, build=False, share=None):
    target, profile, kernel = settings(base, system)
    works = [g["input"] for g in selected.values()]
    installed = {}

    def link(directory):
        installed.update(runtime.install_cache(share, directory), require_prepared=True)

    if share:
        _, spec = runtime.cache_key(target, profile, kernel, works)
        manifest = prepare.read(target["manifest_path"])
        check(prepare.recipe(spec, manifest) == prepare.recipe(share["spec"], manifest), "incompatible S/I images")
    job = runtime.ensure_prepared_image_caches(dict(target, require_prepared=not build), profile, kernel,
                                               works, base, prepare_local=link if share else None)
    prep = await runtime.within_disk_reserve(job, (base,), "density preparation")
    evidence.clean(prep["cleanup"])
    audits = prep["flush_audits"]
    check(len(audits) == len(MIX) and all(
        a["backend"] == profile["name"] and a["build_id"] == target["build_id"] and
        a["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip() and
        (prepare.observed(a) or system == "A" and a["durable_flush"] == "unknown") for a in audits),
        "missing per-image FLUSH audit")
    if installed:
        runtime.validate_installed(installed, prep["root"])
    if share:
        prepare.pair(share, prep)
    if build:
        print(system, len(audits), "images", "reused" if prep["reused"] else "prepared", flush=True)
    return target, profile, kernel, prep
