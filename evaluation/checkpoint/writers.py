"""Attach command and writer identity to the existing C content diagnosis."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from evaluation.setup.next_build import BUILD
from .ownership import FileEvents
from .probes import stream
from .run import python


def frontier_sample(engine, caps):
    """Two interleaved pagemap sweeps. No access to workload bytes or VM RPC."""
    for cap in caps:
        cap.meta["sample"] = dict(start=cap.head(), rounds=[])
    for number in range(2):
        for cap in caps:
            start = engine.now()
            data = b"".join(
                stream.read_at(cap.ring.pm.fileno(), r["base_host_virt_addr"] // stream.PAGE * 8,
                               r["size"] // stream.PAGE * 8)
                for r in cap.ring.spans)
            end = engine.now()
            with cap.path.with_suffix(f".pm{number}").open("xb") as out:
                out.write(data)
            cap.meta["sample"]["rounds"].append(
                dict(start_ns=start, end_ns=end, sha256=sha256(data).hexdigest()))
    for cap in caps:
        cap.meta["sample"]["end"] = cap.head()


class Writers(FileEvents):
    def __init__(self, app, *, branches=False):
        module = "branches/branches.ko" if branches else "writers/writers.ko"
        super().__init__(app, "C", False, rows=2 * stream.ROWS, module=BUILD / module)
        self.branches = branches
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.sample = None

    async def start(self, p):
        # No checkpoint treatment or guest parameter overrides.
        await self.start_stream(p)
        self.active[p.name].meta.update(run_id=p.e.run_id, graph=p.e.graph["digest"])

    def frontier(self, engine, wave):
        if self.branches:
            # Only read producer cursors. No new guest command or checkpoint.
            for path in wave["paths"]:
                cap = self.active[path["id"]]
                cap.meta["frontier"] = cap.head()
            return
        # Only overlap work already scheduled for pruned paths. A late sample
        # cannot delay snapshot creation and will be rejected during analysis.
        saved = [p for p in wave["paths"] if p["save"]]
        if (len(saved) == 2 and saved[0]["parent"] and saved[0]["parent"] == saved[1]["parent"]
                and any(p.get("decision") == "prune" for p in wave["paths"])):
            caps = [self.active[p["id"]] for p in saved]
            self.sample = self.pool.submit(frontier_sample, engine, caps)

    async def retire(self, p):
        if self.branches:
            cap = self.active[p.name]
            cap.meta["retire"] = cap.head()
        if self.sample:
            self.sample.result()
            self.sample = None
        missed = await python(p, "print(open('/proc/idax_observe').readline())")
        self.finish_stream(p, int(missed), [])

    async def close(self):
        self.pool.shutdown()
        await super().close()
