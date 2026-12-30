"""Reuse the same VM fork and event capture as the shared reader fixture."""
import asyncio
from importlib import import_module
from pathlib import Path
import sys

from evaluation.checkpoint.rollout.streams import Streams
from evaluation.workloads.runner.engine import Engine

fixture = import_module("improvements.shared-reads.tests.run")


class Window(fixture.Observe):
    program = Path(__file__).with_name("guest.py").read_text()

    async def start(self, p):
        await Streams.start(self, p)
        action = "prepare()" if not p.parent else f"inspect({p.name == 'left'})"
        await self.action(p, action)


class Gaps(fixture.Observe):
    program = Window.program + "\n" + Path(__file__).with_name("gaps.py").read_text()

    async def start(self, p):
        await Streams.start(self, p)
        if not p.parent:
            await self.action(p, "gap_seed()")
            return
        writer = p.name == "left"
        for action in ("edit", "lookahead", "validate"):
            await self.action(p, f"gap_{action}({writer})")


class Tails(fixture.Observe):
    program = Window.program + "\n" + Path(__file__).with_name("tails.py").read_text()

    async def start(self, p):
        await Streams.start(self, p)
        if not p.parent:
            await self.action(p, "tail_seed()")
            return
        await self.action(p, "tail_read()")
        await self.action(p, f"tail_write({p.name == 'left'})")


if __name__ == "__main__":
    observer = {(): Window, ("--gaps",): Gaps, ("--tails",): Tails}[tuple(sys.argv[3:])]
    asyncio.run(fixture.run(Path(sys.argv[1]).resolve(), sys.argv[2], observer=observer, engine=Engine))
