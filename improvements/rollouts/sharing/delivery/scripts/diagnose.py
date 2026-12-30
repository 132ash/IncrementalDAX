"""Sample each publisher and the concurrent restore, separately from timing."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from evaluation.checkpoint.probes.sources import SourceRoot
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.policy import DELIVERY
from improvements.rollouts.sharing.refill.scripts.diagnose import replay
from improvements.rollouts.sharing.refill.scripts.during import sweep
from improvements.rollouts.sharing.refill.scripts.probe import Streams, layout


class Consumers(Streams):
    """Start one asynchronous observation per pair when its manifest is complete."""

    def __init__(self, task, arm, module):
        super().__init__(task, arm, module)
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.pending = {}
        self.engine = None

    async def after(self, p, op, row, result):
        await super().after(p, op, row, result)
        if not p.name.endswith("-publish") or row["kind"] != "TOOL":
            return
        parent = p.parent
        names = [parent + "-publish", parent + "-restore"]
        check(parent not in self.pending and all(n in self.active for n in names), "missing consumer")
        capture = p.e.saves[parent]["dax"]["capture"]
        self.pending[parent] = self.pool.submit(sweep, p.e, [(n, self.active[n]) for n in names],
                                               [self.paths[n] for n in names], capture, row["event_id"])

    def frontier(self, engine, wave):
        if len(wave["paths"]) == 4:
            check(set(self.pending) == {"alpha", "beta"}, "missing observation")
            for job in self.pending.values():
                job.result()
            self.engine = engine

    def after_exit(self, names):
        # Resolve only frozen extents, after every consumer has exited.
        if not self.engine:
            return
        folder = self.engine.out
        for parent in self.pending:
            snap = self.engine.saves[parent]
            meta = json.loads((folder / (parent + ".json")).read_bytes())
            with closing(SourceRoot(self.engine.bundle(parent), snap["dax"]["capture"]["bindings"])) as root:
                files = layout(root, (folder / (parent + ".events")).read_bytes(), meta)
            paths = ["setup", parent, parent + "-publish", parent + "-restore"]
            data = canonical(dict(files=files, metadata={
                n: sha256((folder / (n + ".json")).read_bytes()).hexdigest() for n in paths}))
            with (folder / (parent + "-sources.json")).open("xb") as out:
                out.write(data)
            snap["refill_sha256"] = sha256(data).hexdigest()

    async def close(self):
        self.pool.shutdown()
        await super().close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("batch", type=Path)
    parser.add_argument("arm", choices=("S", "C"))
    args = parser.parse_args()
    flags = {"handoff_mode": "3", "discard_handoff": "Y"} if args.arm == "C" else {}
    asyncio.run(replay(args.seed, args.batch, args.arm, DELIVERY, Consumers, flags))
