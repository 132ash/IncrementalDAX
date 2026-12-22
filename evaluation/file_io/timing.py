"""One independent sealed 4 MiB version per order. No observer module or reclaim."""
from contextlib import ExitStack

from evaluation.checkpoint.run import python
from evaluation.workloads.runner.events import canonical, check
from . import guest as g
from .refault import open_sources, page_order, residency


WRITES = {"write": "4k", "random": "random"}


class Timing:
    def __init__(self, binary, phase, jobs, files, refs, *, upstream=False):
        self.binary, self.phase, self.jobs = binary, phase, jobs
        self.files, self.refs, self.info = files, refs, {}
        self.upstream = upstream
        self.op = jobs["writer"][1]
        self.order = phase.removeprefix("time-") if self.op == "page" else "pread"
        self.ids = ",".join(map(str, page_order(self.order)))

    async def start(self, p):
        self.info[p.name] = {}
        if not p.parent:
            self.identity = await g.prepare(p, self.binary, self.files, 4, False)
        elif p.name == "writer":
            await python(p, "open('/dev/shm/file-version','w').write('page')")
            write = await g.invoke(p, self.op, g.FILE + "tiny", 4, g.RAM)
            size = g.P if self.op == "page" else 2*g.M
            check(write["ino"] == self.identity["tiny"]["ino"] and write["bytes"] == size
                  and write["calls"] == size // g.P and write["fsync_ns"] > 0, "wrong write")
            self.info[p.name]["write"] = write

    async def retire(self, p):
        version = "base" if p.name == "base" else "page"
        if self.upstream:
            value = await python(p, "print(open('/dev/shm/file-version').read())")
            check(value.strip() == version, "different upstream RAM generation")
            self.info[p.name]["state"] = {"ram": version}
            return
        self.info[p.name]["state"] = await g.state(p, version, count="N")

    async def pair(self, engine, paths):
        check([p.name for p in paths] == ["left", "right"], "read order")
        with ExitStack() as stack:
            if not self.upstream:
                _, files, keys = open_sources(engine, stack)
            for p in paths:
                # A has no IDAX bindings. Never read its backing to manufacture a hot cache.
                before = None if self.upstream else residency(files, keys)
                if not self.upstream and p.name == "right":
                    check(len(before) == 1024, "right file not fully resident")
                method = "mmap" if self.order == "mmap" else "pread"
                record = await g.invoke(p, "timed", g.FILE + "tiny", 4, method, self.ids)
                check(record["hashes"] == self.refs["tiny", self.op]["hashes"], "different timed data")
                self.info[p.name].update(before=before, read=record,
                                         after=None if self.upstream else residency(files, keys))
                (engine.out / "timing.json").write_bytes(canonical(self.info))
