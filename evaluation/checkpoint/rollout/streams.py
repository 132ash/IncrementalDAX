"""Observe real commands and sealed file layouts, without reading payloads."""
from hashlib import sha256

from evaluation.checkpoint.ownership import FileEvents
from evaluation.checkpoint.probes import stream
from evaluation.checkpoint.run import python
from evaluation.workloads.runner.events import check


def layout(root, events, meta):
    """Resolve the parent's successful writes against its immutable ext4 metadata."""
    from collections import defaultdict
    written = defaultdict(set)
    stop = (meta["cut"] - meta["start"]) * stream.RECORD.size
    check(sha256(events).hexdigest() == meta["sha256"], "changed parent stream")
    for off, size, ino, gen, _, kind in stream.RECORD.iter_unpack(memoryview(events)[:stop]):
        if kind == ord("W"):
            written[ino, gen].update(range(off // stream.PAGE, (off + size - 1) // stream.PAGE + 1))
    files = []
    for key, pages in sorted(written.items()):
        size, _ = root.inode(*key)
        runs = []
        for page in sorted(pages):
            source = root.resolve((*key, page))
            if source is None:
                continue
            dev, ino, offset, _, _ = source
            if runs:
                start, count, d, i, base = runs[-1]
                if (start + count, d, i, base + count * stream.PAGE) == (page, dev, ino, offset):
                    runs[-1][1] += 1
                    continue
            runs.append([page, 1, dev, ino, offset])
        files.append([*key, size, runs])
    return files


class Streams(FileEvents):
    """The replay sets guest flags. Only the cold root loads the probe."""

    def __init__(self, task, arm, module):
        check(arm in ("S", "M", "C"), "unsupported session diagnosis")
        # FileEvents' historical control table lacks S. Neither arm uses Observe.start.
        super().__init__(task, "M", False, module=module, rows=2*stream.ROWS)
        self.arm, self.flags = arm, {}
        self.paths = {}

    async def start(self, p):
        await self.start_stream(p, gib=4)
        self.active[p.name].meta.update(run_id=p.e.run_id)
        self.paths[p.name] = p

    async def retire(self, p):
        missed = await python(p, "print(open('/proc/idax_observe').readline())")
        self.finish_stream(p, int(missed), [])
