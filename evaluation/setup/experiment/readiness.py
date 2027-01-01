"""Cold starts, CPU affinity, seed validation, and non-overlapping replay groups."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.runner.backends import BATCHED_REPORT_BUILD, BRANCH_VARIANTS, CLEAR_BUILD, READAHEAD_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.run import read_graph

RECHECKS = ("verify1", "verify2")
CROSSED = ("cross1", "cross2")
RUN = Path(__file__).resolve().parents[2] / "run.sh"
CPUS = ",".join(map(str, range(8, 55, 2)))


def intervals(name):
    return 20 if name in RECHECKS + CROSSED else 5


def asi_manifest(base, arm):
    """Pin native and upstream replays to their own reviewed installations."""
    from evaluation.workloads.common.replay.bpo import BUILD_ID
    from evaluation.workloads.runner.evidence import BUILDS
    check(arm in ("A", "S", "C"), "unknown ASI arm")
    upstream = arm == "A"
    path = base / ("upstream/manifest.json" if upstream else "manifest.json")
    manifest = json.loads(path.read_bytes())
    check(build_identity(manifest) == manifest["build_id"] == (BUILDS["A"] if upstream else BUILD_ID)
          and manifest["build_flavor"] == ("upstream" if upstream else "integrated")
          and (upstream or manifest["standard_kvm"]["build"] == BATCHED_REPORT_BUILD),
          "different ASI build")
    return manifest


def seed_info(base, caps, *, expected_build=READAHEAD_BUILD, graph_paths=None, arms="SC"):
    manifest = json.loads((base / "manifest.json").read_bytes())
    flags = manifest["standard_kvm"]
    if (flags["build"] != expected_build or not flags["base"] or not flags["firstread"]
            or build_identity(manifest) != manifest["build_id"]):
        raise ValueError(f"expected verified build {expected_build}")
    seed = base / "seed"
    target = json.loads((seed / "target.json").read_bytes())
    expected = dict(replay_guest_mib=4096, replay_vcpus=1, optimization_build=expected_build,
                    ram_lower="buffered", guest_expedited=True, host_source="off", fair=True,
                    standard_prefault="ahead", drop_host_caches=False, require_prepared=True)
    if not expected.items() <= target.items():
        raise ValueError("unexpected seed configuration")
    return prepared_info(seed, manifest, caps, graph_paths, arms)


def prepared_info(seed, manifest, caps, graph_paths, arms):
    # Unselected tasks can have additional prebuilt images in the seed.
    # Only those inventory-only labels may use the default lookup on a custom run.
    paths = graph_paths or {}
    images = {read_graph(paths[g])["input"]["spec"]["image"]["reference"]
              for g in caps}
    prepared = []
    for arm in arms:
        backend = BRANCH_VARIANTS[arm]
        seen = set()
        for pointer in sorted((seed / "prepared-caches" / backend).glob("*.json")):
            cache = json.loads(pointer.read_bytes())
            spec = cache["spec"]
            image, = spec["images"]
            if (spec["backend"] != backend or spec["build_id"] != manifest["build_id"]
                    or image in seen or cache["cleanup"]["errors"]):
                raise ValueError("unexpected prepared image")
            seen.add(image)
            prepared.append(dict(arm=arm, key=pointer.stem, image=image.split("@")[-1],
                                 elapsed_ns=cache["image_prewarm_elapsed_ns"],
                                 size=sum(f["size"] for f in cache["files"] if not f["metadata"])))
        if seen != images or len(seen) != len({g.split("-", 1)[0] for g in caps}):
            raise ValueError(f"incomplete preparation for {arm}")
    return manifest["build_id"], prepared


def sample(disk):
    def some(resource):
        line = (Path("/proc/pressure") / resource).read_text().splitlines()[0]
        return int(line.split("total=")[1])

    counters = list(map(int, (disk / "stat").read_text().split()))
    return dict(ns=time.monotonic_ns(), sectors=counters[2] + counters[6], queued=counters[8],
                cpu=some("cpu"), io=some("io"), memory=some("memory"))


def quiet(before, after):
    elapsed = (after["ns"] - before["ns"]) / 1e9
    if elapsed <= 0 or after["queued"]:
        return False
    return all(0 <= after[k] - before[k] <= elapsed * limit
               for k, limit in (("cpu", 20000), ("io", 10000), ("memory", 10000), ("sectors", 8192)))


def settle(base, required):
    # The host is LVM on one partition. Sample the underlying device once,
    # never sum its counters with those of device-mapper.
    device = base.stat().st_dev
    block = Path("/sys/dev/block") / f"{os.major(device)}:{os.minor(device)}"
    if (block / "slaves").is_dir() and any((block / "slaves").iterdir()):
        block, = (block / "slaves").iterdir()
    disk = block.resolve(strict=True)
    if (disk / "partition").exists():
        disk = disk.parent
    samples = [sample(disk)]
    n = 0
    while n < required:
        if len(samples) > 180:
            raise RuntimeError("no quiet host interval before round")
        time.sleep(1)  # Only before the sweep. No sleeps between individual replays.
        samples.append(sample(disk))
        n = n + 1 if quiet(*samples[-2:]) else 0
    if list(Path("/sys/fs/cgroup").glob("asb-*")):
        raise RuntimeError("another ASB service is active")
    return samples


def execute(base, name, order, *, caps, quiet_intervals=None,
            expected_build=READAHEAD_BUILD, graph_paths=None, clear=False, asi=False):
    if not base.is_absolute() or base.is_relative_to(RUN.parents[1]):
        raise ValueError("use a private absolute directory outside the repository")
    if graph_paths is not None:
        for graph, _ in order:
            path = graph_paths.get(graph)
            if graph not in caps or not path or not path.is_absolute() or path.name != graph + ".json":
                raise ValueError("missing or mismatched replay graph path")
    if clear:
        if expected_build not in (CLEAR_BUILD, BATCHED_REPORT_BUILD) or any(a != "S" for _, a in order):
            raise ValueError("guest cache clearing requires the explicit S build")
    seed = base / "seed"
    if asi:
        from .prepare import asi_config
        from evaluation.workloads.runner.policy import asi_cap
        (label, arm), = order
        variant = "I" if arm == "C" else arm
        check((base / "asi.json").is_file() and not clear and expected_build == BATCHED_REPORT_BUILD
              and quiet_intervals == 20 and graph_paths and caps.keys() == graph_paths.keys()
              and set(caps.values()) == {asi_cap(base, arm)} and name == f"{label}-r1-{variant}",
              "unexpected ASI replay settings")
        asi_config(base, arm)
        if arm == "A":
            seed = base / "upstream"
        build, images = prepared_info(seed, asi_manifest(base, arm), caps, graph_paths, "A" if arm == "A" else "SC")
    else:
        arms = "SMC" if any(arm == "M" for _, arm in order) else "SC"
        build, images = seed_info(base, caps, expected_build=expected_build, graph_paths=graph_paths, arms=arms)
    batch = base / name
    subprocess.run([RUN, "repeat", seed, batch], check=True)
    ready = dict(build=build, prepared=images, order=order, cpus=CPUS, node=0,
                 samples=settle(base, quiet_intervals or intervals(name)))
    (batch / "ready.json").write_text(json.dumps(ready))
    for index, (graph, arm) in enumerate(order, 1):
        source = graph if graph_paths is None else graph_paths[graph]
        cmd = ["numactl", "--physcpubind=" + CPUS, "--membind=0", RUN, "replay", batch,
               source, arm, "--wait", "zero", "--cap", str(caps[graph])]
        if clear:
            cmd += ["--clear-cache"]
        if arm == "C":
            cmd += ["--handoff", "indexed"]
        print(name, index, graph, arm, "free GiB", round(shutil.disk_usage(base).free/2**30, 1), flush=True)
        subprocess.run(cmd, check=True)
        folder = batch / "replay" / graph / arm
        r = json.loads((folder / "result.json").read_bytes())
        if (r["status"] != "PASS" or not r["service_cleanup"]["verified"]
                or r["build_id"] != build or r["pre_run_backing_resident_bytes"] != 0
                or r["memory_events"]["max"] or r["cg_events"]["max"]):
            raise ValueError(f"unexpected run {graph} {arm}")


def validate_ready(batch, manifest, order, quiet_intervals=None):
    ready = json.loads((batch / "ready.json").read_bytes())
    check(ready["order"] == [list(x) for x in order]
          and ready["cpus"] == CPUS and ready["node"] == 0
          and ready["build"] == manifest["build_id"], "settings differ")
    samples = ready["samples"]
    n = quiet_intervals or intervals(batch.name)
    check(len(samples) > n and all(b["ns"] - a["ns"] >= 1_000_000_000 and quiet(a, b)
                                  for a, b in zip(samples[-n-1:], samples[-n:])),
          "missing quiet interval")
    return ready


def backing(folder):
    receipt = json.loads((folder / "prepared-cache.json").read_bytes())
    files = sorted((f["device"], f["inode"], f["size"], f["mtime_ns"])
                   for f in receipt["files"] if f["shared"])
    check(files, "no shared payload")
    return receipt["prepared_cache_key"], receipt["prepared_cache_root"], files
