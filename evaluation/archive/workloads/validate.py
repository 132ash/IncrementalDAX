"""Reproduce the defect and the independent reference in a disposable offline A VM."""

import argparse
import asyncio
import time
import uuid
from pathlib import Path

from evaluation.workloads.runner.runtime import load_asb_runtime

from evaluation.archive.workloads.checks import acceptance
from evaluation.workloads.runner.host import ready


class Validation:
    def __init__(self, backend, name, root):
        self.backend, self.name, self.root = backend, name, root
        self.run_id = uuid.uuid4().hex

    async def run(self, work, plan):
        self.origin = time.monotonic_ns()
        sid = await self.backend.create(work)
        stages = []
        try:
            for stage, command, expected in acceptance(self.name, self.root):
                start = time.monotonic_ns()
                result = await self.backend.exec(sid, dict(command=command, timeout=900))
                stages.append(dict(stage=stage, elapsed_ns=time.monotonic_ns() - start, result=result))
                print(
                    stage,
                    result["exit_code"],
                    result["stdout"][-1200:],
                    result["stderr"][-1200:],
                    flush=True,
                )
                if result["exit_code"] != expected or result.get("timed_out"):
                    raise ValueError("unexpected " + stage)
        finally:
            await self.backend.delete(sid)
        return dict(
            run_id=self.run_id,
            elapsed_ns=time.monotonic_ns() - self.origin,
            status="PASS",
            stages=stages,
        )


async def main(args):
    for name in args.tasks:
        work, target, case = await ready(args.target, name, "A")
        folder = args.out / name
        folder.mkdir(parents=True, exist_ok=False)
        result = await load_asb_runtime().run_case(
            case,
            work,
            dict(mode="campaign"),
            target,
            folder,
            engine_factory=lambda backend, _: Validation(backend, name, args.target.parent / "input"),
        )
        print(name, result["status"], result.get("error"), flush=True)
        if result["status"] != "PASS":
            raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("tasks", nargs="+")
    asyncio.run(main(parser.parse_args()))
