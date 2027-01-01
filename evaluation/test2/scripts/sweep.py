"""The test2 entry point. Never replay a slot from a partial or unverified batch."""
import argparse
import asyncio
import os
from pathlib import Path
import shutil
import signal
import sys

from evaluation.workloads.common.sampling.release import idle
from evaluation.workloads.runner.events import check
from . import batch, report
from .inputs import (ARMS, BUILDS, MIX, ROOT, capacity, check_host, graphs, images, registry,
                     runtime, settings)


async def execute(base, selected, action):
    smoke, rows = [], []
    for system in ARMS:
        out = base / f"smoke-{system}"
        if action == "smoke" and not out.exists():
            await batch.run(base, out, selected, system, 2, smoke=True)
        row, _ = report.summarize(out, selected, system, 2, smoke=True)
        check(row["passed"], "failed concurrency smoke")
        smoke.append(row)
        print("smoke", system, row["outcome"], row["tools"], "tools", flush=True)
    if action == "smoke":
        return
    for system in ARMS:
        history, baseline = [], None
        while n := report.next_level(history):
            out = base / f"{system}-{n}"
            if not out.exists():
                check(action == "sweep", f"missing measurement {out.name}")
                await batch.run(base, out, selected, system, n)
            row, times = report.summarize(out, selected, system, n, baseline)
            if n == 1:
                baseline = times
            history.append(row)
            print(out.name, row["outcome"], row["graphs_hour"], row["graph_p95_ratio"], flush=True)
        rows.extend(history)
    if action == "report":
        report.publish(base, selected, rows, smoke)


def release(base, selected):
    cache = base / "prepared-caches"
    check(not list((base / "runtime").glob("*/*")), "runtime still present")
    idle(cache)
    # Retain the preparation records, remove only this batch's verified image sets.
    entries = []
    for system in ARMS:
        target, profile, kernel = settings(base, system)
        key, _ = runtime.cache_key(target, profile, kernel, [g["input"] for g in selected.values()])
        pointer = cache / profile["name"] / (key + ".json")
        prep = report.read(pointer)
        path = Path(prep["root"])
        check(path.resolve(strict=True) == path and path.parent == pointer.parent and
              path.name.startswith(key[:16]+"-") and prep == report.read(path / "prepared.json"),
              "foreign image set")
        runtime.validate_cache(path, prep["files"])
        entries.append((system, pointer, path))
    records = base / "released"
    records.mkdir()
    for system, pointer, path in entries:
        pointer.rename(records / f"{system}.json")
        shutil.rmtree(path)
        pointer.parent.rmdir()
    cache.rmdir()


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("base", type=Path)
    p.add_argument("action", choices=("preflight", "prepare", "smoke", "sweep", "report", "release"))
    args = p.parse_args()
    base, action = args.base, args.action
    check(os.geteuid() == 0 and base.resolve(strict=True) == base and base.is_dir()
          and not base.is_relative_to(ROOT) and base.name.startswith("idax-test2-"), "private test2 batch required")
    check_host()
    selected = graphs()
    registration = dict(graphs={k: g["digest"] for k, g in selected.items()}, builds=BUILDS,
                        sequence=list(MIX)*4, levels=list(report.LEVELS), batch=base.name)
    if action == "preflight":
        for system in ARMS:
            t, _, _ = settings(base, system)
            print(system, t["backend"], t["build_id"][:8])
        with runtime.writer_lock(), registry(base, selected):
            print("Verified", *registration["graphs"], flush=True)
        print("Free GiB", capacity(base)/2**30)
        return
    with runtime.writer_lock():
        register = base / "registration.json"
        if action == "prepare" and not register.exists():
            check(not any(base.iterdir()), "new batch must be empty")
            capacity(base)
            runtime.write_json(register, registration)
        check(report.read(register) == registration, "wrong test2 registration")
        if action == "release":
            release(base, selected)
        elif action == "report":
            await execute(base, selected, action)
        else:
            check(not (base / "released").exists(), "closed batch")
            capacity(base)
            with registry(base, selected):
                if action == "prepare":
                    await images(base, selected, "A", build=True)
                    _, _, _, static = await images(base, selected, "S", build=True)
                    await images(base, selected, "I", build=True, share=static)
                    print("Free GiB", capacity(base)/2**30)
                else:
                    await execute(base, selected, action)


if __name__ == "__main__":
    async def run():
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
        await main()

    try:
        asyncio.run(run())
    except (ValueError, RuntimeError) as error:
        sys.exit(str(error))
