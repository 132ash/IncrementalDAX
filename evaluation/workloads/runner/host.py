"""Prepare or verify the image cache for one workload and backend."""

import asyncio
from .backends import DEFAULT_IDAX, VERSION_BUILD, version_options
import json
from pathlib import Path

from evaluation.workloads.runner.backends import BRANCH_VARIANTS, ablation_policy, get_profile
from evaluation.workloads.runner.runtime import load_asb_runtime, resolve_target

from evaluation.workloads.inputs import ROLLOUT_GUEST, rollout_workload, workload


def repeat(source, destination):
    """Start a fresh replay batch using the original sealed backing inodes."""
    source = source.resolve(strict=True)
    destination = destination.resolve()
    config = json.loads((source / "target.json").read_bytes())
    images = source / "prepared-caches"
    if (not config.get("fair") or config.get("require_prepared") is not True
            or config.get("image_cache_root") != str(images)
            or not images.is_dir() or images.resolve() != images
            or not any(images.glob("*/*.json"))):
        raise ValueError("expected an original prepared replay batch")
    if destination.is_relative_to(source):
        raise ValueError("keep repeat batches outside the source batch")
    # Replay verifies key, identities, boot, FLUSH, mount and zero residency
    # again. Do not copy or touch the payloads here.
    config.update(runtime_root=str(destination / "runtime"), repeat_of=str(source))
    destination.mkdir(mode=0o750, parents=True, exist_ok=False)
    with (destination / "target.json").open("x") as stream:
        json.dump(config, stream, indent=2)


def target_for_arm(config, variant):
    """Unqualified init selects the IDAX profile only for C in a mixed batch."""
    if "idax_default" not in config:
        return config
    if (config["idax_default"] is not True or type(config.get("explicit_guest")) is not bool
            or not DEFAULT_IDAX.items() <= config.items()):
        raise ValueError("inconsistent default IDAX profile")
    if variant == "C":
        return config
    other = {k: v for k, v in config.items() if k not in DEFAULT_IDAX and k not in ("idax_default", "explicit_guest")}
    if config["explicit_guest"]:
        other.update(replay_vcpus=config["replay_vcpus"], replay_guest_mib=config["replay_guest_mib"])
    return dict(other, optimization_build="opt19-next")


async def ready(target_file, name, variant, build=False, *, version_trace=False,
                synthetic=None, prepare_local=None, replay=False, rollout=False):
    config = target_for_arm(json.loads(Path(target_file).read_bytes()), variant)
    if "repeat_of" in config and (build or not replay):
        raise ValueError("a repeat batch is replay-only, prepare images in the source batch")
    backend = BRANCH_VARIANTS[variant]
    policy = ablation_policy(backend, fair=True)
    config.setdefault("optimization_build", "opt19-next")
    target = resolve_target(backend, config)
    target.update(persistent_shell=True, require_prepared=not build)
    if target.get("drop_host_caches") or not config.get("fair"):
        raise ValueError("expected fair per-image eviction")
    runtime = load_asb_runtime()
    if rollout:
        if variant != "A" or replay or synthetic is not None:
            raise ValueError("online rollout sampling requires upstream A")
        if "replay_guest_mib" in config or "replay_vcpus" in config:
            if (config.get("replay_vcpus"), config.get("replay_guest_mib")) != ROLLOUT_GUEST:
                raise ValueError("rollout sampling requires 1x4096")
        work = rollout_workload(name)
    elif "replay_guest_mib" in config or "replay_vcpus" in config:
        cpu, memory = config.get("replay_vcpus"), config.get("replay_guest_mib")
        if synthetic is not None or not (build or replay):
            raise ValueError("guest memory overrides require a replay batch")
        if type(cpu) is not int or type(memory) is not int or (cpu, memory) not in ((1, 4096), (2, 768)):
            raise ValueError("unknown replay guest size")
        work = workload(name, memory_mib=memory, vcpu=cpu)
    else:
        work = workload(name) if synthetic is None else synthetic
    profile = get_profile(backend, fair=True)
    kernel = runtime.load_kernel_profile(target["kernel_profile"])
    root = Path(target["image_cache_root"])
    if build:
        root.mkdir(parents=True, exist_ok=True)
    job = runtime.ensure_prepared_image_caches(target, profile, kernel, [work], root,
                                               **({"prepare_local": prepare_local} if prepare_local else {}))
    if build:
        with runtime.writer_lock():
            prep = await runtime.within_disk_reserve(job, (root,), "optimization preparation")
    else:
        prep = await job
    target["expected_prepared"] = {k: prep[k] for k in ("root", "spec", "files")}
    target.update(policy)
    options = {}
    if not build and target.get("optimization_build") == VERSION_BUILD:
        batch = Path(target_file).resolve().parent
        if Path(target["runtime_root"]) != batch / "runtime":
            raise ValueError("version runtime must belong to this batch")
        target["version_trace"] = version_trace
        env = version_options(target["version_mode"], trace=version_trace, root=batch)
        if "IDAX_COMPACT_REUSE_DIR" in env:
            Path(env["IDAX_COMPACT_REUSE_DIR"]).mkdir(mode=0o700)
        target["capture_options"] = options["env"] = env
    return (
        work,
        target,
        dict(
            policy,
            **options,
            backend=backend,
            sequence=1,
            batch=Path(target_file).parent.name,
            scenario=name,
            monitor_profile="light",
        ),
    )


if __name__ == "__main__":
    import sys

    for task in sys.argv[3:]:
        for arm in sys.argv[2]:
            _, t, _ = asyncio.run(ready(sys.argv[1], task, arm, build=True))
            print(arm, task, t["expected_prepared"]["root"], flush=True)
