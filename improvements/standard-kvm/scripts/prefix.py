"""Causal digest searches over a direct parent. No access to child layouts."""
from collections import Counter
from dataclasses import dataclass, field

from evaluation.workloads.runner.events import check
from . import matches, segments

WIDTH = 1024
RATE = 64
ENTRY = segments.ENTRY


class Index:
    def __init__(self, parent, block):
        self.block = block
        if block:
            pages = sorted(entry for f in parent for entry in f.entries(False))
            check(len({b for b, _ in pages}) == len(pages), "overlapping parent files")
            self.groups = [pages[i:i+WIDTH] for i in range(0, len(pages), WIDTH)]
            self.cost = [ENTRY * len(group) for group in self.groups]
            offsets, self.dropped = segments.sparse_index(pages, RATE)
            self.postings = {d: [i // WIDTH for i in v] for d, v in offsets.items()}
        else:
            self.groups = parent
            self.cost = [matches.manifest_size(f) for f in parent]
            self.postings, self.dropped = matches.index(parent, "sample", RATE)
        self.bytes = ENTRY * sum(map(len, self.postings.values()))

    def manifest(self, n):
        return self.groups[n] if self.block else list(self.groups[n].entries(False))


@dataclass(slots=True)
class Query:
    chosen: set = field(default_factory=set)
    locations: dict = field(default_factory=dict)
    samples: int = 0
    used: bool = False
    neighbor: tuple | None = None


class Search:
    """Charge every retrieval unless a retained copy exists. Never backfill a miss."""

    def __init__(self, index, budget, retain=False):
        self.index, self.budget = index, budget
        self.retain = retain
        self.active = {}
        self.loaded = set()
        self.stats = Counter()
        self.peak = self.live = 0

    def close(self, key):
        q = self.active.pop(key, None)
        if q:
            self.stats["no_sample"] += not q.samples
            self.stats["no_manifest"] += not q.chosen
            self.stats["no_hit"] += not q.used
            if not self.retain:
                self.live -= sum(self.index.cost[n] for n in q.chosen)

    def load(self, q, n, near=False):
        if n in q.chosen or len(q.chosen) >= (4 if self.index.block else 1):
            return
        cached = self.retain and n in self.loaded
        size = 0 if cached else self.index.cost[n]
        if self.stats["manifest_bytes"] + size > self.budget:
            self.stats["over_budget"] += 1
            return
        pages = self.index.manifest(n)
        for pos, (b, digest) in enumerate(pages):
            q.locations.setdefault(digest, (b, n, pos))
        self.stats.update(manifests=1, manifest_bytes=size, neighbors=int(near), cached=int(cached),
                          rows_scanned=len(pages))
        self.live += size
        self.peak = max(self.live, self.peak)
        self.loaded.add(n)
        q.chosen.add(n)

    def probe(self, key, digest, block=None):
        """Use only this sample and earlier ones. Return a reason, not a truth label."""
        if key not in self.active:
            self.stats["queries"] += 1
            self.active[key] = Query()
        q = self.active[key]
        self.stats["probes"] += 1
        if not digest or digest == matches.ZERO:
            self.stats["zero" if digest else "unobserved"] += 1
            q.neighbor = None
            return "skip"
        if segments.sampled(digest, RATE):
            q.samples += 1
            self.stats["lookups"] += 1
            choices = self.index.postings.get(digest, ())
            self.stats["lookup_miss"] += not choices
            if choices and digest not in q.locations:
                self.load(q, choices[0])
        # Permit the next adjacent parent segment on sequential input, without
        # waiting for a future vote or seeing the rest of the child segment.
        if q.neighbor and q.neighbor[0] == block and digest not in q.locations:
            self.load(q, q.neighbor[1], near=True)
        q.neighbor = None
        if not q.chosen:
            return "none"
        self.stats["checks"] += 1
        loc = q.locations.get(digest)
        if loc is None:
            return "miss"
        _, n, pos = loc
        if self.index.block and pos == WIDTH - 1 and n + 1 < len(self.index.groups):
            q.neighbor = block + 1, n + 1
        self.stats["matches"] += 1
        q.used = True
        return "hit"

    def finish(self):
        for key in list(self.active):
            self.close(key)
        check(self.live == (self.stats["manifest_bytes"] if self.retain else 0)
              and self.stats["manifest_bytes"] <= self.budget, "search budget")
        fields = ("queries no_sample no_manifest no_hit probes unobserved zero lookups lookup_miss "
                  "over_budget manifests cached neighbors manifest_bytes rows_scanned checks matches").split()
        return dict(index_bytes=self.index.bytes, dropped_keys=self.index.dropped,
                    budget=self.budget, **{k: self.stats[k] for k in fields},
                    distinct=len(self.loaded), peak_manifest_bytes=self.peak)


class Stream:
    """Group arrival order, including every unknown and zero. No LBA resorting."""

    def __init__(self, index, budget, retain=False):
        self.search = Search(index, budget, retain)
        self.count = 0

    def probe(self, digest, block):
        if self.count % WIDTH == 0:
            self.search.close(0)
        self.count += 1
        return self.search.probe(0, digest, block)


class Trials:
    def __init__(self, parent, budget):
        files, blocks = Index(parent, False), Index(parent, True)
        check(files.bytes == blocks.bytes and files.dropped == blocks.dropped, "unequal indexes")
        self.early, self.file = Search(files, budget), Search(files, budget)
        self.block, self.request = Stream(blocks, budget), Stream(blocks, budget)
        self.hot_file, self.hot_block = Search(files, budget, True), Stream(blocks, budget, True)
        self.pending = {}
        self.revoked = self.changed = self.hint_checks = 0

    def cancel(self, f, i):
        if self.pending.get(f, {}).pop(i, None):
            self.revoked += 1

    def reset(self, f):
        self.revoked += len(self.pending.pop(f, {}))
        self.early.close(f)
        self.file.close(f)
        self.hot_file.close(f)

    def write(self, f, i, seq, digest):
        self.cancel(f, i)
        if self.early.probe(f, digest) == "hit":
            self.pending.setdefault(f, {})[i] = (seq, digest)

    def submit(self, f, i, block, digest):
        hint = self.pending.get(f, {}).pop(i, None)
        self.hint_checks += hint is not None
        if hint and hint[1] != digest:
            self.changed += 1
            hint = None
        early = "hit" if hint else self.early.probe(f, digest)
        return (hint[0] if hint else 0, early,
                self.file.probe(f, digest), self.block.probe(digest, block),
                self.hot_file.probe(f, digest), self.hot_block.probe(digest, block))

    def results(self):
        for f in list(self.pending):
            self.reset(f)
        return {"file_w": dict(**self.early.finish(), revoked=self.revoked, changed=self.changed,
                               hint_checks=self.hint_checks),
                "file_b": self.file.finish(), "block_b": self.block.search.finish(),
                "block_Q": self.request.search.finish(), "file_b_cached": self.hot_file.finish(),
                "block_b_cached": self.hot_block.search.finish()}
