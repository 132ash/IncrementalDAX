"""Decode private page fingerprints up to a natural command or exit boundary."""
from dataclasses import dataclass

from evaluation.workloads.runner.events import check
from .stream import PAGE, RECORD
from .writers import Version, WriterCut


@dataclass(slots=True)
class BranchPage(Version):
    digest: bytes | None = None
    valid: int = 0
    links: int = 0
    confirmed: bool = False


class BranchCut(WriterCut):
    """Keep absolute ring cursors, including both prefix rows of each sample."""

    page_type = BranchPage

    def __init__(self, meta):
        super().__init__(meta)
        self.start = self.cursor = meta["start"]
        self.end = meta["end"]
        check(0 <= self.start <= self.end and meta["missed"] == 0, "incomplete branch stream")
        self.lengths = {}
        self.windows = []
        cursor = self.start
        for op in meta["ops"]:
            check(cursor <= op["start"] <= op["end"] <= self.end, "invalid command window")
            self.windows.extend(((op["start"], False), (op["end"], True)))
            cursor = op["end"]
        self.windows.append((self.end, False))

    def sample(self, seq, row, app, digest, eof, valid, links):
        off, size, ino, gen, _, tag = row
        f = ino, gen
        write = tag == ord("w")
        index = off // PAGE if write else off
        check(0 <= valid <= PAGE and eof < 1 << 63, "invalid fingerprint length")
        if valid:
            check(index * PAGE + valid <= eof, "fingerprint beyond EOF")
            if write:
                check(valid == min(PAGE, eof - index * PAGE) and off + size <= eof,
                      "wrong write fingerprint range")
        self.event(seq, row, app)
        page = self.files.get(f, {}).get(index)
        if write:
            if valid and app:
                self.lengths[f] = eof
            else:
                self.lengths.pop(f, None)
            if page:
                page.confirmed = False
                page.digest = digest if valid and app else None
                page.valid, page.links = (valid, links) if app else (0, 0)
        elif page:
            # A growing file can turn a previous tail into a longer page.
            # Only compare hashes over exactly the same valid byte range.
            page.confirmed = bool(valid and valid == page.valid)
            if page.confirmed:
                check(page.digest == digest, "writeback fingerprint mismatch")
            if valid:
                page.links = links

    def consume(self, data, stop):
        """Consume another prefix of one validated archive without forcing a freeze."""
        check(self.cursor <= stop <= self.end and
              len(data) == (self.end - self.start) * RECORD.size, "invalid branch cursor or size")
        for boundary, app in self.windows:
            if self.cursor >= stop:
                break
            if boundary <= self.cursor:
                continue
            limit = min(boundary, stop)
            lo = (self.cursor - self.start) * RECORD.size
            hi = (limit - self.start) * RECORD.size
            rows = RECORD.iter_unpack(memoryview(data)[lo:hi])
            for row in rows:
                kind = chr(row[-1])
                if kind == "[":
                    second, event = next(rows, None), next(rows, None)
                    check(second and second[-1] == ord("]") and not second[3] and
                          event and chr(event[-1]) in "wb", "split or malformed fingerprint")
                    digest = RECORD.pack(*row)[:28] + second[4].to_bytes(4, "little")
                    self.cursor += 3
                    self.sample(self.cursor, event, app, digest, *second[:3])
                else:
                    check(kind not in "]wb", "missing fingerprint prefix")
                    self.cursor += 1
                    self.event(self.cursor, row, app)
                    if kind in "NTXHV":
                        self.lengths.pop(row[2:4], None)
            check(self.context is None, "split writer record")
            if app and limit == boundary:
                # Incomplete write_end spans cannot acquire the next action's writer.
                self.unknown.update(self.pending)
        check(self.cursor == stop, "incomplete branch prefix")
