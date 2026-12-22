"""Offline reconciliation of file pages, successful guest requests and source reads."""

import json
from collections import Counter
from hashlib import sha256

from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.workloads.runner.events import check


def pages(runs, bindings):
    """Keys for file offset, LBA, inode+offset (host) and versioned binding (guest)."""
    payload = [b for b in bindings if b["kind"] == 0]
    bodies = {b["slot"]: b for b in payload}
    check(
        len(bodies) == len(payload) == len({(b["binding"], b["generation"]) for b in payload}),
        "duplicate slot or binding",
    )
    result = []
    for start, count, block, slot, pos in runs:
        check(start == len(result) and count > 0, "broken file run")
        if slot == -1:
            result.extend((block + i, None, None) for i in range(count))
            continue
        b = bodies[slot]
        check(pos >= 0 and pos % PAGE == 0 and pos + count * PAGE <= b["length"], "unaligned source")
        for i in range(count):
            off = pos + i * PAGE
            result.append(
                (block + i, (*b["identity"], off), (b["binding"], b["generation"], b["offset"] + off))
            )
    return result


def events(directory, name):
    meta = json.loads((directory / (name + ".json")).read_bytes())
    raw = (directory / (name + ".events")).read_bytes()
    check(
        meta["branch"] == name
        and not meta["missed"]
        and sha256(raw).hexdigest() == meta["sha256"]
        and len(raw) == (meta["end"] - meta["start"]) * RECORD.size,
        "bad guest stream",
    )

    def window(row):
        check(meta["start"] <= row["start"] <= row["stop"] <= meta["end"], "bad event window")
        lo, hi = (RECORD.size * (row[k] - meta["start"]) for k in ("start", "stop"))
        return (
            (chr(tag), off, size, ino, gen, extra)
            for off, size, ino, gen, extra, tag in RECORD.iter_unpack(memoryview(raw)[lo:hi])
        )

    return window


def demand(rows, kinds=(1,)):
    return {
        (binding, gen, pos)
        for tag, off, n, binding, gen, kind in rows
        if tag == "D" and kind in kinds
        for pos in range(off, off + n, PAGE)
    }


def histogram(values):
    return " ".join(f"{n}x{k}" for n, k in sorted(Counter(values).items()))


def requests(rows, target):
    """Retain reissues. A zero-byte completion carries no data."""
    fields = {
        "Q": "issued",
        "K": "completed",
        "J": "requeued",
        "q": "read_issued",
        "k": "read_completed",
        "j": "read_requeued",
        "!": "flush",
        "=": "flushed",
        "?": "flush_requeue",
    }
    counts, sizes = Counter(), []
    writes, reads = Counter(), Counter()
    for tag, sector, size, fua, preflush, status in rows:
        if tag not in fields:
            continue
        if status:
            counts["errors"] += 1
            continue
        name = fields[tag]
        counts[name] += 1
        counts[name + "_B"] += size
        if tag == "Q":
            counts["fua"] += fua
            counts["preflush"] += preflush
        if tag in "Kk" and size:
            check(sector % 8 == 0 and size % PAGE == 0, "partial request requires sector accounting")
            if tag == "K":
                sizes.append(size)
            (writes if tag == "K" else reads).update(range(sector // 8, sector // 8 + size // PAGE))
    out = {
        k: counts[k]
        for k in (
            *fields.values(),
            "issued_B",
            "completed_B",
            "requeued_B",
            "read_completed_B",
            "fua",
            "preflush",
            "errors",
        )
    }
    out.update(
        data_completions=len(sizes),
        empty_completions=counts["completed"] - len(sizes),
        file_write_B=sum(writes[b] for b in target) * PAGE,
        file_read_B=sum(reads[b] for b in target) * PAGE,
        written_pages=len(target & writes.keys()),
        read_pages=len(target & reads.keys()),
        write_balance_B=counts["issued_B"] - counts["requeued_B"] - counts["completed_B"],
        read_balance_B=counts["read_issued_B"] - counts["read_requeued_B"] - counts["read_completed_B"],
        completion_sizes=histogram(sizes),
    )
    return out, writes, reads


def classify(old, new, ids, left, right, pairs):
    stats = Counter()
    for i in ids:
        block, source, guest = new[i]
        if old:
            stats["same_lba"] += old[i][0] == block
            stats["same_source"] += old[i][1] == source and old[i][2] == guest
        l, r = pairs.get(source, (None, None))
        check((l is None or l > 0) and (r is None or r > 0), "masked PFN")
        both = guest is not None and guest in left and guest in right
        stats["left"] += guest in left
        stats["right"] += guest in right
        stats["both"] += both
        stats["shared"] += both and l is not None and l == r
        stats["different"] += l is not None and r is not None and l != r
        stats["unpaired"] += l is None or r is None
    return dict(pages=len(ids), **stats)
