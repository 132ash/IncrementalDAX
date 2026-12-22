"""Reconstruct one frozen ext4 cut from the private file and block stream."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from evaluation.checkpoint.probes.stream import PAGE
from evaluation.workloads.runner.events import check


@dataclass(slots=True)
class Page:
    spans: list = field(default_factory=list)
    version: int = 0
    last_bytes: int = 0
    growth: int = 0
    first_issue: int = 0
    prior_io: tuple = ()
    pfn: int = 0
    replaced: bool = False
    allocated: int = 0
    mapping: int = 0
    attrs: int = 0
    initialized: int = 0
    bio: int = 0
    sector: int = 0
    conversion: int = 0
    issue: int = 0
    completed: int = 0
    retries: int = 0
    error: bool = False
    census: int = 0
    state: int = 0
    disk: int = 0

    def write(self, seq, offset, count, pfn):
        # Merge modified bytes but never carry an old submission into a rewrite.
        a, b = offset, offset + count
        kept = []
        for start, stop in self.spans:
            if stop < a or b < start:
                kept.append((start, stop))
            else:
                a, b = min(start, a), max(stop, b)
        kept.append((a, b))
        self.spans = kept
        if self.bio:
            self.error |= not self.verified_io
            self.prior_io = self.version, self.bio, self.issue, self.completed
        self.last_bytes = count
        self.version, self.pfn = seq, pfn
        self.replaced = False
        self.bio = self.sector = self.conversion = 0
        self.first_issue = self.issue = self.completed = self.retries = 0

    @property
    def size(self):
        return sum(b - a for a, b in self.spans)

    @property
    def verified_io(self):
        return (self.version < self.bio < self.first_issue <= self.issue < self.completed and not self.error
                and self.sector > 0 and self.sector % 8 == 0)


class Cut:
    """An independent version table for one lineage edge on one device."""

    page_type = Page

    def __init__(self):
        self.files = defaultdict(dict)
        self.classes = {}
        self.eof = {}
        self.inodes = {}
        self.unknown = set()
        self.written = Counter()
        self.success = Counter()
        self.pending = {}
        self.created = set()
        self.requests = defaultdict(Counter)
        self.inflight = Counter()
        self.completions = []
        self.owners = {}
        self.stats = Counter()
        self.markers = {}

    def drop(self, f, reason):
        for page in self.files.pop(f, {}).values():
            self.stats[reason + "_pages"] += 1
            self.stats[reason + "_bytes"] += page.size
            for sector in (page.mapping, page.sector):
                if self.owners.get(sector) is page:
                    del self.owners[sector]

    def request(self, seq, kind, off, size, error):
        # Attribute every covered sector. Partial or reused blocks are unknown.
        bucket = self.requests["sync" if "E" in self.markers else
                               "scan" if "S" in self.markers else "before"]
        if not size:
            bucket[kind + "_empty"] += 1
            return
        check(size <= 2**32 - 1, "invalid request length")
        if kind == "Q":
            self.inflight[off, size] += 1
        elif self.inflight[off, size]:
            self.inflight[off, size] -= 1
            if not self.inflight[off, size]:
                del self.inflight[off, size]
        else:
            self.stats["unpaired"] += 1
        if kind == "K":
            self.completions.append((seq, off, size))
        bucket[kind] += 1
        bucket[kind + "_bytes"] += size
        for sector in range(off // 8 * 8, off + (size + 511) // 512, 8):
            page = self.owners.get(sector)
            if page is None:
                continue
            if not page.bio or error or off > sector or (sector + 8 - off) * 512 > size:
                page.error = True
            if kind == "Q":
                if page.issue:
                    page.error = True
                page.first_issue = page.first_issue or seq
                page.issue = seq
            elif kind == "J":
                if not page.issue or page.completed:
                    page.error = True
                page.retries += 1
                page.issue = 0
            else:
                if not page.issue or page.completed:
                    page.error = True
                page.completed = seq

    def extent(self, seq, f, off, size, extra):
        start, count = divmod(off, 1 << 32)
        check(0 < count <= 32768 and size and size % 8 == 0 and extra < 8, "invalid extent")
        for i in range(count):
            sector = size + i * 8
            # A NEW allocation starts a new block lifetime. Conversion after
            # successful I/O is not a second allocation.
            if extra & 1 and (old := self.owners.pop(sector, None)):
                old.error = True
            if page := self.files.get(f, {}).get(start + i):
                if page.mapping and page.mapping != sector:
                    page.error = True
                if extra & 1:
                    if page.allocated:
                        page.error = True
                    self.owners[sector] = page
                    page.allocated, page.mapping, page.attrs = seq, sector, extra
                    page.initialized = 0 if extra & 2 else seq
                elif extra == 4 and page.mapping == sector == page.sector and page.verified_io:
                    page.initialized = seq
                elif extra & 2:
                    page.initialized = 0

    def event(self, seq, row, app):
        off, size, ino, gen, extra, tag = row
        kind, f = chr(tag), (ino, gen)
        if kind in "CI":
            check("S" in self.markers and "E" not in self.markers and f not in self.inodes,
                  "invalid census order")
        if kind in "SEZ":
            check(kind not in self.markers and size == PAGE and extra == 3, "unexpected ext4 cut")
            self.markers[kind] = (seq, off, f)
        elif kind in "QKJ":
            self.request(seq, kind, off, size, extra)
            self.stats[kind] += 1
            self.stats["rq_errors"] += bool(extra)
        elif kind in "NTXHV":
            self.drop(f, "invalidated")
            if kind == "N":
                self.created.add(f)
            if kind in "NT":
                self.classes[f] = "new" if kind == "N" else "truncated"
                self.eof[f] = off
            if kind == "H":
                self.unknown.add(f)
            self.stats[kind] += 1
        elif kind == "P" or kind == "A" and extra & 10 == 10:
            self.unknown.add(f)
            self.stats["shared_events"] += 1
        elif kind == "W" and app:
            check(0 < size <= 0x7ffff000 and off + size < 1 << 63, "invalid write")
            if self.pending.pop(f, None) != (off, off + size):
                self.stats["range_mismatches"] += 1
                self.unknown.add(f)
            if f in self.created:
                self.stats["created_write_bytes"] += size
            self.stats["writes"] += 1
            self.stats["write_bytes"] += size
            label = self.classes.get(f, "existing")
            self.stats[label + "_write_bytes"] += size
            if f in self.eof:
                left, right = max(off, self.eof[f]), off + size
                self.stats["growth_bytes"] += max(0, right - left)
                while left < right:
                    stop = min(right, (left // PAGE + 1) * PAGE)
                    if page := self.files.get(f, {}).get(left // PAGE):
                        page.growth += stop - left
                    left = stop
                self.eof[f] = max(self.eof[f], off + size)
            else:
                self.stats["unknown_eof_bytes"] += size
            if extra:
                self.stats["direct_bytes"] += size
                self.unknown.add(f)
            self.success[f] += size
        elif kind == "W":
            self.unknown.add(f)
        elif kind == "w":
            check(0 < size <= PAGE - off % PAGE, "unsupported multi-page write_end")
            if not app:
                self.stats["outside_bytes"] += size
                self.unknown.add(f)
                return
            start, stop = self.pending.get(f, (off, off))
            if stop != off:
                self.stats["range_mismatches"] += 1
                self.unknown.add(f)
            self.pending[f] = start, off + size
            self.written[f] += size
            page = self.files[f].setdefault(off // PAGE, self.page_type())
            # Keep ownership across rewrites to detect reuse or late completions.
            self.stats["rewrites"] += bool(page.version)
            page.write(seq, off % PAGE, size, extra)
        elif kind == "I":
            self.inodes[f] = off, size, extra
        elif kind in "+-U" and f in self.files:
            check(0 < size <= 1 << 18, "invalid folio")
            for i in range(off, off + size):
                if page := self.files[f].get(i):
                    page.replaced = True
        elif kind == "M":
            self.extent(seq, f, off, size, extra)
        elif kind in "bC":
            page = self.files.get(f, {}).get(off)
            if kind == "b" and size and (old := self.owners.get(size)) and old is not page:
                old.error = True
                if page:
                    page.error = True
            if not page:
                return
            if kind == "C":
                check(not page.census, "duplicate census")
                page.census, page.disk, page.state = seq, size, extra
            else:
                if page.bio or not size or extra & 2 or page.mapping and page.mapping != size:
                    page.error = True
                page.bio, page.sector, page.conversion = seq, size, extra
                if size:
                    self.owners[size] = page
        elif kind not in "RFDAL+-U":
            raise ValueError("lost or unknown ownership event " + kind)

    def replay(self, rows, meta):
        cursor, ops = meta["start"], iter(meta["ops"])
        op = next(ops, None)
        for row in rows:
            if cursor == meta["cut"]:
                break
            while op and cursor >= op["end"]:
                op = next(ops, None)
            self.event(cursor + 1, row, op and op["start"] <= cursor)
            cursor += 1
        check(cursor == meta["cut"] and list(self.markers) == list("SEZ"), "incomplete cut")
        s, e, z = self.markers.values()
        check(meta["before_save"] < s[0] < e[0] < z[0] == cursor and s[2] == e[2] == z[2]
              and s[1] <= e[1] and not meta["missed"],
              "mixed cut or device")
        self.cut, self.end = s[0], e[0]
        self.stats["scan_ns"] = e[1] - s[1]
        self.stats["write_end_bytes"] = sum(self.written.values())
        self.unknown.update(self.pending)
        for f in self.written.keys() | self.success.keys():
            if self.written[f] != self.success[f]:
                self.unknown.add(f)
                self.stats["unmatched_bytes"] += abs(self.written[f] - self.success[f])
        for f in list(self.files):
            if f in self.unknown or f not in self.inodes:
                self.drop(f, "unknown")
            elif not self.inodes[f][1]:
                self.drop(f, "unlinked")
            else:
                eof = self.inodes[f][0]
                for index, p in self.files[f].items():
                    check(index * PAGE + max(b for a, b in p.spans) <= eof, "stale file version")
        return {(*f, i): page for f, group in self.files.items() for i, page in group.items()}
