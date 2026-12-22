"""Validate a branch archive and find inherited versions read by its application."""
from collections import defaultdict
from hashlib import sha256
import json

from evaluation.workloads.runner.events import check
from .stream import PAGE, RECORD

SHARED_WRITE = 0x08 | 0x02  # VM_SHARED | VM_WRITE in the locked guest
ACTIONS = {"TOOL", "SCORE", "VERIFY", "ARTIFACT"}


def frozen_record(path, meta):
    """Ignore resumed parent activity. Only the frozen prefix reaches children."""
    first = meta["before_save"]
    size = RECORD.size
    with path.open("rb") as src:
        src.seek((first - meta["start"]) * size)
        data = src.read()
    marks = [i for i, row in enumerate(RECORD.iter_unpack(data)) if row[-1] == ord("Z")]
    check(len(marks) == 1, "expected one successful freeze")
    pos = marks[0] * size
    return first + marks[0] + 1, data[pos:pos + size]


def archive(folder, path, events, start):
    branch = path["id"]
    raw = (folder / (branch + ".json")).read_bytes()
    meta = json.loads(raw)
    stream = folder / (branch + ".events")
    data = stream.read_bytes()
    check(meta["branch"] == branch and meta["parent"] == path["parent"]
          and meta["start"] == start and meta["missed"] == 0
          and len(data) == (meta["end"] - start) * RECORD.size
          and sha256(data).hexdigest() == meta["sha256"], "incomplete or mixed stream")
    cursor = start
    expected = [e for e in events if e["branch_id"] == branch and e["kind"] in ACTIONS]
    for op, goal in zip(meta["ops"], expected, strict=True):
        check(all(op[k] == goal[k] for k in ("kind", "index", "event_id"))
              and cursor <= op["start"] <= op["end"] <= meta["end"], "wrong command window")
        cursor = op["end"]
    if path["save"]:
        check(cursor <= meta["before_save"] < meta["cut"] <= meta["end"]
              and frozen_record(stream, meta)[0] == meta["cut"], "invalid frozen prefix")
    else:
        check(meta["before_save"] is None and meta["cut"] is None, "unexpected save")
    return meta, data, dict(branch=branch, records=len(data) // RECORD.size,
                            metadata_sha256=sha256(raw).hexdigest(),
                            **{k: meta[k] for k in ("parent", "start", "cut", "end", "missed",
                                                   "sha256", "module_sha256")})


def reread(rows, meta, parents, mapped=None, *, writers=False):
    """Count each inherited page once, including successful file faults.

    Command windows use absolute ring cursors. Mutations between commands
    also end a version. A later invalidation cannot undo an earlier read.
    """
    first, end = meta["start"], meta["end"]
    if meta["missed"] != 0 or not 0 <= first <= end:
        raise ValueError("incomplete branch stream")
    previous = first
    windows = []
    for op in meta["ops"]:
        if not previous <= op["start"] <= op["end"] <= end:
            raise ValueError("invalid action window")
        if op["kind"] in ACTIONS:
            windows.append((op["start"], op["end"]))
        previous = op["end"]

    live = defaultdict(set)
    for ino, gen, index in parents:
        live[ino, gen].add(index)
    seen = set()
    action = 0
    cursor = first
    for off, size, ino, gen, extra, tag in rows:
        pos = cursor
        cursor += 1
        kind = chr(tag)
        if kind not in "RFwWPTHXNVALD+-UMbQJKCISZE" and not (writers and kind == "@"):
            raise ValueError("lost or unknown ownership event")
        if kind not in "RFwWPTHXNVA":
            continue
        pages = live.get((ino, gen))
        if not pages:
            continue
        if kind in "THXNV":
            del live[ino, gen]
            continue
        if kind in "RFA":
            while action < len(windows) and windows[action][1] <= pos:
                action += 1
            active = action < len(windows) and windows[action][0] <= pos
        if kind == "A":
            # As in the historical trace, CPU stores through a writable
            # shared mapping cannot be reconstructed from syscall results.
            stop = off + (size + PAGE - 1) // PAGE
            if extra & SHARED_WRITE == SHARED_WRITE:
                live[ino, gen] = {i for i in pages if not off <= i < stop}
            elif active and mapped is not None:
                mapped.update((ino, gen, i) for i in pages if off <= i < stop)
            continue
        if kind in "RF":
            if not active or (kind == "R" and extra):
                continue
        # F/P carry a page index. Successful read_iter, write_iter and
        # write_end carry byte ranges, including short and unaligned I/O.
        if kind in "FP":
            indices = (off,)
        else:
            if not 0 < size <= 0x7ffff000 or off + size > (1 << 63) - 1:
                raise ValueError("invalid successful I/O range")
            indices = range(off // PAGE, (off + size - 1) // PAGE + 1)
        if kind in "WwP":
            pages.difference_update(indices)
        else:
            seen.update((ino, gen, i) for i in indices if i in pages)
    if cursor != end:
        raise ValueError("branch record count differs from cursors")
    return seen
