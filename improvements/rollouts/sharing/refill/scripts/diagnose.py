"""Replay the frozen Log4j2 sessions with file events, outside cost measurement."""
from evaluation.checkpoint.rollout.replay import replay
import argparse
import asyncio
from pathlib import Path

from evaluation.workloads.runner.policy import SMOKE
from .probe import Probe
from .during import During


async def diagnose(seed, batch, arm, during):
    await replay(seed, batch, arm, SMOKE, During if during else Probe)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("batch", type=Path)
    parser.add_argument("arm", choices=("S", "M"))
    parser.add_argument("--during", action="store_true")
    args = parser.parse_args()
    asyncio.run(diagnose(args.seed, args.batch, args.arm, args.during))
