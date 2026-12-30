"""Read demand and inheritance from versioned page events."""

from evaluation.checkpoint.probes.records import SHARED_WRITE
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.workloads.runner.events import check


def records(meta, raw, end):
    """Count demand in TOOL windows only. Invalidations count in every window."""
    ops = iter(meta["ops"])
    op = next(ops, None)
    data = memoryview(raw)[:(end - meta["start"]) * RECORD.size]
    for cursor, row in enumerate(RECORD.iter_unpack(data), meta["start"]):
        while op and op["end"] <= cursor:
            op = next(ops, None)
        tool = bool(op and op["start"] <= cursor and op["kind"] == "TOOL")
        off, size, ino, gen, extra, tag = row
        kind = chr(tag)
        check(kind in "RFwWPTHXNVALD+-UMbQJKCISZEqjk!=?", "unknown file_rq event")
        yield kind, (ino, gen), off, size, extra, tool


def index(files, bindings):
    sizes, sources = {}, {}
    limits = {tuple(b["identity"]): b["length"] for b in bindings if b["kind"] == 0 and b["slot"]}
    for ino, gen, size, runs in files:
        check((ino, gen) not in sizes and size >= 0, "duplicate or invalid inode")
        sizes[ino, gen] = size
        end = 0
        for page, n, dev, inode, pos in runs:
            end_page = page + n
            check(page >= end and n > 0 and end_page * PAGE <= size and pos >= 0 and pos % PAGE == 0
                  and pos + n * PAGE <= limits.get((dev, inode), 0), "invalid incremental extent")
            for i in range(n):
                sources[ino, gen, page + i] = (dev, inode, pos + i * PAGE)
            end = end_page
    check(len(set(sources.values())) == len(sources), "ambiguous file aliases")
    return sizes, sources


def indices(kind, off, size):
    if kind in "+-U":
        check(0 < size <= 1 << 18, "invalid folio")
        return range(off, off + size)
    if kind in "FP":
        return (off,)
    if kind == "A":  # pgoff, length in bytes
        return range(off, off + (size + PAGE - 1) // PAGE)
    check(0 < size <= 0x7ffff000 and off + size < 1 << 63, "invalid file I/O")
    return range(off // PAGE, (off + size - 1) // PAGE + 1)


class Cache:
    """Track a matched add/remove pair. A bare miss never establishes eviction."""
    def __init__(self, parent=None):
        self.resident = parent.resident.copy() if parent else {}
        self.lost = parent.lost.copy() if parent else set()
        self.born = {}
        self.tool_lost = set()
        self.child = bool(parent)

    def event(self, key, kind, pfn, tool=False):
        old = self.resident.pop(key, None)
        self.born.pop(key, None)
        if kind == "+":
            self.resident[key] = pfn
            if self.child:
                self.born[key] = "refill" if key in self.lost else "unknown"
                if tool and key in self.tool_lost:
                    self.born[key] = "tool_refill"
        self.tool_lost.discard(key)
        if kind == "-" and old == pfn:
            self.lost.add(key)
            if tool and self.child:
                self.tool_lost.add(key)
        else:
            self.lost.discard(key)


def parent(rows, sizes, sources):
    cache, written, touched, excluded = Cache(), set(), set(), set()
    pending = {}
    for kind, f, off, size, extra, tool in rows:
        if f not in sizes:
            continue
        if kind in "THXNV":
            # Allow initial creation/truncation only before observed page history.
            if f in touched:
                excluded.add(f)
        elif kind == "A" and extra & SHARED_WRITE == SHARED_WRITE:
            excluded.add(f)
        elif kind in "+-U":
            touched.add(f)
            for i in indices(kind, off, size):
                cache.event((*f, i), kind, extra + i - off)
        elif kind == "w" and tool:
            # Match contiguous successful write_end fragments to write_iter.
            # An ambiguous write order disqualifies the entire file.
            touched.add(f)
            start, end = pending.get(f, (off, off))
            if (off != end or not 0 < size <= PAGE - off % PAGE
                    or cache.resident.get((*f, off // PAGE)) != extra):
                excluded.add(f)
            pending[f] = (start, off + size)
        elif kind == "W" and tool:
            touched.add(f)
            if pending.pop(f, None) != (off, off + size) or extra:
                excluded.add(f)
            written.update((*f, i) for i in indices(kind, off, size))
        elif kind == "P" or kind in "wW" and not tool:
            excluded.add(f)
    excluded.update(pending)
    live = {k: sources[k] for k in written if k in sources and k[:2] not in excluded}
    tail = sum(0 < sizes[k[:2]] - k[2] * PAGE < PAGE for k in written)
    hot = len(live.keys() & cache.resident.keys())
    missing = len(live.keys() & cache.lost)
    counts = dict(written=len(written), tail=tail, excluded=len(written) - len(live) - tail,
                  eligible=len(live), ordinary=hot, evicted=missing, unknown=len(live) - hot - missing)
    return live, cache, counts
