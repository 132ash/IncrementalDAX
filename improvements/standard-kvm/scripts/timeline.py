"""Keep every pre-bio observation, even if the inode or the write later disappears."""
from collections import Counter
from dataclasses import dataclass

from evaluation.checkpoint.probes.branches import BranchCut, BranchPage
from evaluation.checkpoint.probes.stream import PAGE
from evaluation.checkpoint.probes.writeback import Page
from evaluation.workloads.runner.events import check


@dataclass(slots=True)
class Slot(BranchPage):
    start: int = 0
    full: int = 0
    cycle: Page | None = None
    lost: bool = False


@dataclass(slots=True)
class Submission:
    key: tuple
    first: bool
    start: int
    full: int
    version: int
    success: int
    allocated: int
    attrs: int
    bio: int
    sector: int
    flags: int
    lost: bool
    digest: bytes | None
    same_write: bool
    hint: int = 0
    early: str = ""
    file: str = ""
    block: str = ""
    hot_file: str = ""
    hot_block: str = ""
    request: str = ""
    first_issue: int = 0
    retries: int = 0
    issue: int = 0
    completed: int = 0
    converted: int = 0
    ended: int = 0
    reused: bool = False
    repeat_lba: bool = False

    def io(self):
        return (self.sector > 0 and not self.flags & 2 and
                self.bio < self.first_issue <= self.issue < self.completed)

    def mapped(self):
        return (self.io() and 0 < self.version < self.allocated < self.bio and self.attrs == 7 and
                self.flags == 1 and self.completed < self.converted and
                (not self.ended or self.ended > self.converted))


class Timeline(BranchCut):
    """One work disk, one path, one ordered prefix. No child seal is visible here."""

    page_type = Slot

    def __init__(self, meta, trials=None):
        super().__init__(meta)
        self.trials = trials
        self.submissions = []
        self.latest = {}
        self.by_sector = {}
        self.running = {}
        self.written_blocks = set()
        self.counters = Counter()
        self.sample_digest = None

    def sample(self, seq, row, app, digest, eof, valid, links):
        if valid:
            self.counters[chr(row[-1]) + "_hash_bytes"] += valid
        self.sample_digest = digest if valid == PAGE else None
        super().sample(seq, row, app, digest, eof, valid, links)
        self.sample_digest = None

    def request(self, seq, kind, off, size, error):
        # A trace has no request ID. Reject partial or overlapping requests
        # instead of assigning an ambiguous completion to a convenient version.
        check(not error and off % 8 == size % PAGE == 0, "partial or failed request")
        super().request(seq, kind, off, size, error)
        if not size:
            return
        self.counters[kind + "_pages"] += size // PAGE
        for sector in range(off, off + size // 512, 8):
            if kind == "Q":
                check(sector not in self.running, "overlapping issues")
                s = self.by_sector.get(sector)
                if s and s.completed:
                    s.reused = True
                    s = None
                if self.trials:
                    # Only a proxy. There is no payload fingerprint on Q itself.
                    available = s and not s.ended and not s.lost and s.key[:2] not in self.unknown
                    choice = self.trials.request.probe(s.digest if available else None, sector // 8)
                if s:
                    s.first_issue = s.first_issue or seq
                    s.issue = seq
                    if self.trials:
                        s.request = choice
                self.running[sector] = off, size, s
                continue
            check(sector in self.running, "unpaired request")
            begin, length, s = self.running.pop(sector)
            check((off, size) == (begin, length), "split completion")
            if kind == "J":
                if s:
                    s.retries += 1
                    s.issue = 0
                continue
            if s:
                s.completed = seq
                s.repeat_lba = sector in self.written_blocks
                self.counters["paired"] += 1
            self.written_blocks.add(sector)

    def extent(self, seq, f, off, size, extra):
        super().extent(seq, f, off, size, extra)
        start, count = divmod(off, 1 << 32)
        for j in range(count):
            sector = size + j * 8
            s = self.by_sector.get(sector)
            if not s:
                continue
            if extra & 1:
                check(s.io(), "new allocation during unresolved submission")
                s.reused = True
                del self.by_sector[sector]
            elif (extra == 4 and s.key == (*f, start + j) and s.io()
                  and s.flags == 1 and not s.converted and not s.ended):
                s.converted = seq

    def submit(self, seq, f, i, sector, flags, p):
        key = (*f, i)
        check(not sector or sector % 8 == 0, "unaligned b")
        if sector and (old := self.by_sector.get(sector)):
            check(old.io(), "ambiguous repeated submission")
            old.reused = True
        new_write = p is not None and not p.bio
        digest = self.sample_digest if not flags & 2 else None
        s = Submission(key, key not in self.latest, p.start if new_write else 0,
                       p.full if new_write else 0, p.version if new_write else 0,
                       p.success if new_write and p.success > p.version else 0,
                       p.allocated if p and p.mapping == sector else 0, p.attrs if p else 0,
                       seq, sector, flags, not new_write or p.lost or p.replaced or f in self.unknown,
                       digest, bool(new_write and digest and p.valid == PAGE and p.digest == digest))
        if self.trials:
            s.hint, s.early, s.file, s.block, s.hot_file, s.hot_block = self.trials.submit(
                f, i, sector // 8, digest)
        self.submissions.append(s)
        self.latest[key] = s
        if sector:
            self.by_sector[sector] = s

    def event(self, seq, row, app):
        off, size, ino, gen, extra, tag = row
        kind = chr(tag)
        if kind in "RFDC":
            # C still belongs to the original validator, not the selector.
            return super().event(seq, row, app)
        f = ino, gen
        self.counters[kind] += 1
        if kind in "NTXHV":
            if self.trials:
                self.trials.reset(f)
            for i, p in self.files.get(f, {}).items():
                if p.bio:
                    self.latest[(*f, i)].ended = seq
                else:
                    self.counters["dropped_dirty"] += 1
        elif kind in "+-U" and self.trials:
            for i in range(off, off + size):
                self.trials.cancel(f, i)
        elif kind == "P" or kind == "A" and extra & 10 == 10:
            if self.trials:
                self.trials.reset(f)
        elif kind == "L":
            self.counters["replace"] += bool(extra)
        elif kind == "b":
            self.submit(seq, f, off, size, extra, self.files.get(f, {}).get(off))
        elif kind == "w":
            i = off // PAGE
            p = self.files.get(f, {}).get(i)
            if p and p.bio:
                self.latest[(*f, i)].ended = seq
                p.start = p.full = 0
                p.cycle = Page()
                p.lost = False
            if self.trials:
                eligible = app and f not in self.unknown
                self.trials.write(f, i, seq, self.sample_digest if eligible else None)
            if p and p.start:
                p.lost |= p.replaced or p.pfn != extra
            super().event(seq, row, app)
            if app:
                p = self.files[f][i]
                p.start = p.start or seq
                if p.cycle:
                    p.cycle.write(seq, off % PAGE, size, extra)
                if not p.full and (p.cycle or p).size == PAGE:
                    p.full = seq
            return
        super().event(seq, row, app)

    def validate(self):
        c = self.counters
        check(not self.running and not self.inflight and not self.stats["unpaired"]
              and not self.stats["range_mismatches"] and c["Q_pages"] - c["J_pages"] == c["K_pages"]
              and c["paired"] == sum(s.io() for s in self.submissions), "inconsistent guest I/O")
        return dict(**{k: c[k] for k in ("w", "W", "N", "T", "X", "V", "H", "L", "replace", "U",
                                         "dropped_dirty", "b", "Q", "J", "K", "Q_pages", "J_pages",
                                         "K_pages", "paired")},
                    add=c["+"], remove=c["-"], shared=self.stats["shared_events"],
                    outside_bytes=self.stats["outside_bytes"], w_hash_bytes=c.get("w_hash_bytes"),
                    b_hash_bytes=c.get("b_hash_bytes"),
                    other_K=c["K_pages"] - c["paired"], distinct_lba=len(self.written_blocks),
                    repeat_lba=c["K_pages"] - len(self.written_blocks))
