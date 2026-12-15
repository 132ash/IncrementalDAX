"""Prepare the pinned AgentENV and IDAX images before sampling or replay.

Run from the repository root with python3 -m evaluation.rollout.prepare_images.
Each task gets the same cache key as a single campaign. Use --combined for
the exact set of images in a cluster mix. No task commands or model calls run.
"""
import argparse
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import signal

from evaluation.workloads.contracts import load_tasks
from .backends import MAIN_BACKENDS, VARIANTS, a_options, add_a_arguments, backend_options, get_profile
from .runtime import load_asb_runtime, resolve_target


async def prepare(args):
    config = json.loads(args.target.read_text()) if args.target else {}
    tasks = load_tasks()
    workloads = []
    for name in dict.fromkeys(args.task):
        if name not in tasks:
            raise ValueError(f"unknown task: {name}")
        task = tasks[name]
        workloads.append(dict(spec=dict(task_id=name, image=task["image"],
                                        memory_mib=task["resources"]["memory_mib"])))
    batches = [workloads] if args.combined else [[w] for w in workloads]
    runtime = load_asb_runtime()
    targets = []
    for backend in (VARIANTS.values() if getattr(args, 'ablation', False) else MAIN_BACKENDS):
        options = backend_options(config, backend, args)
        if getattr(args, 'ablation', False):
            options.update(fair=True, a_direct_io=True, a_damon=True)
        target = resolve_target(backend, options)
        # An explicit preparation may populate a strict target. A check never
        # starts a service, including on a cache miss or after a host reboot.
        target.update(persistent_shell=True, require_prepared=args.check)
        for workload in workloads:
            runtime.image_reference(target, workload)
        targets.append((target, get_profile(backend, fair=target.get("fair", False), **a_options(target)),
                        runtime.load_kernel_profile(target["kernel_profile"])))

    rows = []
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    try:
        with nullcontext() if args.check else runtime.writer_lock():
            for batch in batches:
                for target, profile, kernel in targets:
                    root = Path(target["image_cache_root"])
                    if not args.check:
                        root.mkdir(parents=True, exist_ok=True)
                    operation = runtime.ensure_prepared_image_caches(target, profile, kernel, batch, root)
                    if args.check:
                        receipt = await operation
                    else:
                        receipt = await runtime.within_disk_reserve(operation, (root,), "image preparation")
                    rows.append(dict(tasks=[w["spec"]["task_id"] for w in batch],
                                     backend=profile["name"], build_id=target["build_id"],
                                     images=receipt["spec"]["images"], root=receipt["root"],
                                     reused=receipt["reused"], elapsed_ns=receipt["image_prewarm_elapsed_ns"]))
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, help="same target JSON as sampling and replay")
    parser.add_argument("--task", action="append", required=True, help="task ID, repeat for independent campaigns")
    parser.add_argument("--combined", action="store_true", help="prepare one cluster mix containing all listed tasks")
    parser.add_argument("--ablation", action="store_true", help="prepare A, A-drop (shared), S and C")
    parser.add_argument("--check", action="store_true", help="check caches without starting a service or VM")
    add_a_arguments(parser)
    args = parser.parse_args(argv)
    if args.ablation and (args.a_direct_io or args.a_damon or args.combined):
        parser.error("the ablation requires separate task images and locked A settings")
    try:
        rows = asyncio.run(prepare(args))
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(status="PASS", prepared=rows), indent=2))


if __name__ == "__main__":
    main()
