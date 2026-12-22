"""Resolve successful buffered writes, including partial rewrites, in a frozen cut."""
from dataclasses import dataclass
from struct import Struct, unpack_from

from evaluation.workloads.runner.events import check
from .stream import MASK, PAGE, PRESENT, RECORD, offset
from .writeback import Cut, Page

WRITER = Struct("<16sI8sI")


def writer(row):
    comm, pid, suffix, kind = WRITER.unpack(RECORD.pack(*row))
    check(kind == ord("@") and pid > 0, "invalid writer context")
    return comm.rstrip(b"\0"), pid, suffix.rstrip(b"\0")


def stable_frame(sweeps, pfn):
    """Require the same present, nonzero host frame at both observations."""
    pos = offset(pfn) // PAGE * 8
    first, last = (unpack_from("<Q", data, pos)[0] for data in sweeps)
    if first & last & PRESENT:
        check(first & MASK and last & MASK, "masked host frames")
        if first & MASK == last & MASK:
            return first & MASK


@dataclass(slots=True)
class Version(Page):
    actor: tuple | None = None
    success: int = 0
    mixed: bool = False
    read: int = 0
    removed: int = 0


class WriterCut(Cut):
    """Use the writeback validator's version, truncation and completion rules."""

    page_type = Version

    def __init__(self, meta):
        super().__init__()
        self.ops = iter(meta["ops"])
        self.action = next(self.ops, None)
        self.context = None

    def event(self, seq, row, app):
        off, size, ino, gen, extra, tag = row
        kind, f = chr(tag), (ino, gen)
        if kind == "+":
            check(size == 1, "cannot infer subpage frame for a large folio")
        if self.context is not None:
            check(kind == "W", "orphan writer context")
        if kind == "@":
            self.context = writer(row)
            return
        if kind == "W":
            check(self.context is not None, "missing writer context")
            while self.action and seq > self.action["end"]:
                self.action = next(self.ops, None)
            if app:
                check(self.action and self.action["start"] <= seq - 2, "split writer record")
                actor = (self.action["kind"], self.action["index"], *self.context)
                for index in range(off // PAGE, (off + size - 1) // PAGE + 1):
                    page = self.files.get(f, {}).get(index)
                    if page:
                        page.mixed |= page.actor is not None and page.actor != actor
                        page.actor, page.success, page.read = actor, seq, 0
            self.context = None
        elif kind in "+-U" and f in self.files:
            for index in range(off, off + size):
                page = self.files[f].get(index)
                if page:
                    page.removed = page.removed or seq
        elif kind == "w" and app:
            page = self.files.get(f, {}).get(off // PAGE)
            if page:
                page.removed = 0
        elif app and kind in "RF" and not extra and f in self.files:
            indices = (off,) if kind == "F" else range(off // PAGE, (off + size - 1) // PAGE + 1)
            for index in indices:
                page = self.files[f].get(index)
                if page and page.success:
                    page.read = seq
        super().event(seq, row, app)
