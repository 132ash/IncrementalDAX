"""Prepare or verify the image cache for one workload and backend."""

import asyncio
from .backends import VERSION_BUILD, version_options
import json
from pathlib import Path

from evaluation.workloads.runner.backends import BRANCH_VARIANTS, ablation_policy, get_profile
from evaluation.workloads.runner.runtime import load_asb_runtime, resolve_target

from evaluation.workloads.inputs import workload


async def ready(target_file, name, variant, build=False, *, version_trace=False,
                synthetic=None, prepare_local=None):
    config = json.loads(Path(target_file).read_bytes())
    backend = BRANCH_VARIANTS[variant]
    policy = ablation_policy(backend, fair=True)
    config.setdefault("optimization_build", "opt19-next")
    target = resolve_target(backend, config)
    target.update(persistent_shell=True, require_prepared=not build)
    if target.get("drop_host_caches") or not config.get("fair"):
        raise ValueError("expected fair per-image eviction")
    runtime = load_asb_runtime()
    work = workload(name) if synthetic is None else synthetic
    profile = get_profile(backend, fair=True)
    kernel = runtime.load_kernel_profile(target["kernel_profile"])
    root = Path(target["image_cache_root"])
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
