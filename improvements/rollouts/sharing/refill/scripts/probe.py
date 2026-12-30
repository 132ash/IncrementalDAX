"""Private file_rq streams and non-faulting frame observations for a two-child replay."""
from evaluation.checkpoint.rollout.streams import Streams, layout
from contextlib import closing
from hashlib import sha256
import json

from evaluation.checkpoint.lifecycle import shared_observation
from evaluation.checkpoint.ownership import FileEvents
from evaluation.checkpoint.probes import stream
from evaluation.checkpoint.probes.sources import SourceRoot
from evaluation.checkpoint.run import python
from evaluation.checkpoint.writers import frontier_sample
from evaluation.workloads.runner.events import canonical, check


class Probe(Streams):
    def __init__(self, task, arm, module):
        check(arm in ("S", "M"), "expected an S or M diagnosis")
        super().__init__(task, arm, module)
        self.siblings = None

    def frontier(self, engine, wave):
        paths = [self.paths[r["id"]] for r in wave["paths"]]
        if len(paths) == 1 and paths[0].parent is None:
            return
        parent = paths[0].parent
        check(len(paths) == 2 and parent and paths[1].parent == parent and self.siblings is None,
              "expected one pair of successors")
        capture = engine.saves[parent]["dax"]["capture"]
        check(capture["guest_root"]["incremental_dax"] is (self.arm == "M")
              and not capture["handoff_enabled"], "wrong diagnostic switches")
        caps = [self.active[p.name] for p in paths]
        # Both VMs stay alive at the normal frontier. Two interleaved RAM
        # sweeps, followed by three interleaved file mapping sweeps on M.
        frontier_sample(engine, caps)
        frames = shared_observation(paths, capture) if self.arm == "M" else []
        for cap in caps:
            cap.meta["sources_end"] = cap.head()
        self.siblings = (engine, parent, [p.name for p in paths], frames)

    def after_exit(self, names):
        if self.siblings is None:
            return
        engine, parent, children, frames = self.siblings
        check(names == children, "changed successor order")
        cut = engine.saves[parent]["dax"]["capture"]
        folder = engine.out
        info = (folder / (parent + ".json")).read_bytes()
        with closing(SourceRoot(engine.bundle(parent), cut["bindings"])) as root:
            files = layout(root, (folder / (parent + ".events")).read_bytes(), json.loads(info))
        data = canonical(dict(run_id=engine.run_id, arm=self.arm, parent=parent,
                              children=children, files=files, frames=frames,
                              metadata={k: sha256((folder / (k + ".json")).read_bytes()).hexdigest()
                                        for k in [parent, *children]}))
        with (folder / "refill.json").open("xb") as out:
            out.write(data)
        engine.saves[parent]["refill_sha256"] = sha256(data).hexdigest()
