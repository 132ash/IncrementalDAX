"""Small graph, cut 2. Compare frozen GPAs with committed RAM, without retaining payloads."""

from bisect import bisect_left
from hashlib import sha256
import json
import mmap
import os
from pathlib import Path
import re
import stat
from struct import Struct

from evaluation.checkpoint.memory_index import memory_index
from evaluation.checkpoint.probes.stream import PAGE, offset
from evaluation.workloads.runner.events import check

RAM = 8 << 30
HEADER = Struct("<24sIIQQQ")
MAGIC = b"LSMT\0\1\2\0" + bytes.fromhex("657e63d29444084ca2d2c8ec4fcfae8a")
SEGMENT = Struct("<QQ")
INVALID = (1 << 50) - 1
ZERO = 1 << 55
ZEROS = bytes(PAGE)
FILES = [("data", i * 2017 % 4096, 1 if i else 64) for i in range(41)] + [
    ("warm", 0, 1), ("warm", 1, 2)
]


def _pattern(file, index, seq):
    return sha256(f"{file}/{index}/{seq}".encode()).digest() * 128


TARGET = [_pattern(*item) for item in FILES]
OLD = [_pattern(name, index, 0) for name, index, _ in FILES]


def capture(service: Path, sid: str):
    """Call before deleting the writer. No host virtual addresses enter the receipt."""
    check(sid and Path(sid).name == sid and sid != "..", "invalid RAM export owner")
    base = service / "firecracker-work/managed-snapshots" / sid
    paths = list(base.glob("*/mem_overlaybd/ram-export.json"))
    check(len(paths) == 1 and paths[0].resolve(strict=True) == paths[0].absolute(),
          "missing or redirected writer export")
    info = json.loads(paths[0].read_bytes())
    check(info["memory_size"] == RAM and info["zeroed_enabled"] is True, "unexpected RAM export")
    ranges = []
    end = zero_pages = 0
    for r in info["ranges"]:
        begin, length, zero, discarded = (r[k] for k in ("image_offset", "length", "zeroed", "discarded"))
        check(type(begin) is int and type(length) is int and end <= begin and length > 0
              and not (begin % PAGE or length % PAGE) and begin + length <= RAM
              and type(zero) is type(discarded) is bool and (not zero or discarded),
              "invalid writer RAM range")
        end = begin + length
        ranges.append((begin // PAGE, end // PAGE, zero, discarded))
        if zero:
            zero_pages += length // PAGE
    check(zero_pages == info["zero_pages"] == info["detected_zero_pages"], "wrong RAM ZERO count")
    return ranges


def _layout(mem, requested):
    """Reuse the existing sector and payload-density checks, then locate explicit ZERO."""
    end = len(mem) - PAGE
    head = HEADER.unpack_from(mem)
    tail = HEADER.unpack_from(mem, end)
    check(head == (MAGIC, 390, 7, 0, 0, RAM) and tail[:3] == (MAGIC, 390, 6)
          and tail[3] >= PAGE and tail[-1] == RAM, "unexpected opt19 RAM format")
    pages = memory_index(mem)
    zeros = set()
    padding = False
    for pos in range(tail[3], end, SEGMENT.size):
        low, high = SEGMENT.unpack_from(mem, pos)
        if low == INVALID:
            check(not high, "bad RAM padding")
            padding = True
            continue
        check(not padding and not high >> 56, "unexpected RAM index tag or padding")
        if high & ZERO:
            # A split extent may start inside a page. Find the segment containing
            # each page's first sector. memory_index already checked both edges.
            start = low & INVALID
            stop = start + (low >> 50)
            left = bisect_left(requested, (start + 7) // 8)
            right = bisect_left(requested, (stop + 7) // 8)
            zeros.update(requested[left:right])
    return pages, zeros


def _content(i, page):
    if page == TARGET[i]:
        return "target"
    if page == OLD[i]:
        return "old"
    return "zeros" if page == ZEROS else "other"


def _read(directory, descriptor, image, copies=None):
    digest, size = descriptor["digest"], descriptor["size"]
    check(re.fullmatch("sha256:[a-f0-9]{64}", digest) and type(size) is int
          and size >= 2 * PAGE and size % PAGE == 0, "invalid RAM descriptor")
    path = directory / (digest.replace(":", "_") + ".overlaybd.commit")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(fd)
        check(stat.S_ISREG(before.st_mode) and before.st_size == size, "invalid RAM file or size")
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mem:
            check("sha256:" + sha256(mem).hexdigest() == digest, "RAM layer digest mismatch")
            pages, zeros = _layout(mem, sorted(x for x in image if x is not None))
            result = []
            for i, page in enumerate(image):
                if page is None:
                    result.append(("unknown", "unknown"))
                elif page in pages:
                    off = pages[page] * PAGE
                    result.append(("payload", _content(i, mem[off:off + PAGE])))
                elif page in zeros:
                    result.append(("zero", "zeros"))
                else:
                    result.append(("hole", "unknown"))
            if copies is not None:
                # Only 4 KiB-aligned complete payload pages, never the index,
                # padding, or ZERO records. A match does not establish ownership.
                lookup = {b: i for i, b in enumerate(TARGET)}
                for physical in pages.values():
                    off = physical * PAGE
                    i = lookup.get(mem[off:off + PAGE])
                    if i is not None:
                        copies[i] += 1
        after = path.lstat()
        check(os.path.samestat(before, after) and after.st_size == size
              and before.st_mtime_ns == after.st_mtime_ns and before.st_ctime_ns == after.st_ctime_ns,
              "RAM layer changed during inspection")
    return result


def inspect(repository: Path, layers: list, gpas: list[int], *, export=None) -> list[dict]:
    """Resolve oldest-to-newest RAM descriptors. -1 denotes a missing folio sample.

    With an opt19 uncompressed writer export, check that the measured range
    and the committed top-layer record agree, including hole vs explicit ZERO.
    """
    check(len(layers) >= 2, "cut 2 needs a parent RAM layer")
    check(len(gpas) == len(FILES) and all(type(x) is int and (x == -1 or x >= 0 and x % PAGE == 0)
                                         for x in gpas), "invalid opt19 GPA sample")
    image = [offset(x // PAGE) // PAGE if x != -1 else None for x in gpas]
    known = [x for x in image if x is not None]
    check(len(set(known)) == len(known), "duplicate opt19 GPA")
    directory = (repository / "managed-layers").absolute()
    check(directory.resolve(strict=True) == directory, "redirected RAM directory")
    parent = [("hole", "unknown")] * len(gpas)
    for layer in layers[:-1]:
        for i, record in enumerate(_read(directory, layer, image)):
            if record[0] != "hole":
                parent[i] = record
    copies = [0] * len(gpas)
    current = _read(directory, layers[-1], image, copies)
    rows = []
    for i, (kind, content) in enumerate(current):
        matched = kind == "payload" and content == "target"
        visible = parent[i][1] if kind == "hole" else content
        missing = kind == "unknown"
        row = dict(ram_record=kind, ram_parent=parent[i][0], ram_parent_content=parent[i][1],
                   ram_content=visible, ram_export_bytes=None if missing else PAGE * (kind == "payload"),
                   ram_target_bytes=None if missing else PAGE * matched, ram_copies=copies[i],
                   ram_other_copies=None if missing else copies[i] - matched,
                   ram_range="unknown", ram_discarded=None)
        if export is not None and not missing:
            row["ram_range"] = "hole"
            for lo, hi, zero, discarded in export:
                if lo <= image[i] < hi:
                    row.update(ram_range="zero" if zero else "payload", ram_discarded=discarded)
                    break
            check(row["ram_range"] == kind, "writer RAM range disagrees with committed layer")
        rows.append(row)
    return rows
