"""Join one frozen generation of old folios to its sealed disk and RAM.

The physical address is only a transient join key. A match concerns this
particular old location, never anonymous copies elsewhere in the guest.
"""
from bisect import bisect_right
from collections import Counter
from contextlib import closing
from hashlib import sha256
import mmap
import os
from pathlib import Path
import re
import stat
from struct import Struct

from evaluation.checkpoint.probes.sources import SourceRoot
from evaluation.checkpoint.probes.stream import PAGE, offset
from evaluation.workloads.runner.events import check
from . import ram


RECORD = Struct("<12Q32s")
COUNTERS = ("removed installed eligible sent acked busy alloc_failed failed timeouts "
            "ranges calls tlb_ns wait_ns host_ns held peak_held sentinels verified "
            "bad_sentinel samples lost").split()
FLAGS = ("removed installed eligible sent acked reused verified writeback_hint before_sync").split()
ZERO_HASH = sha256(bytes(PAGE)).hexdigest()
GUARD_HASH = sha256(b"\xa5" * PAGE).hexdigest()


def discard_counts(value: str) -> dict:
    """Guest cumulative counters, except held (live) and samples (this cut)."""
    parts = value.split()
    check(len(parts) == len(COUNTERS) and all(re.fullmatch(r"[0-9]+", v) for v in parts),
          "invalid native_cache discard_counts")
    return dict(zip(COUNTERS, map(int, parts), strict=True))


def _decode(raw, stride):
    check(type(stride) is int and stride > 0 and len(raw) % RECORD.size == 0
          and len(raw) <= RECORD.size * 32768, "invalid discard sample size or period")
    rows, image = [], []
    for epoch, ino, igen, logical, gpa, bid, gen, off, sector, flags, error, n, digest in RECORD.iter_unpack(raw):
        check(n == len(rows) * stride and (not rows or epoch == rows[0]["epoch"]),
              "missing or mixed discard samples")
        check(ino and igen < 1 << 32 and (logical | gpa | off) % PAGE == 0,
              "invalid discard page coordinates")
        if sector == (1 << 64) - 1:
            sector = None
        check(sector is None or sector % 8 == 0, "unaligned discard sector")
        row = dict(epoch=epoch, ordinal=n, ino=ino, igen=igen, logical=logical,
                   index=logical // PAGE, binding=bid, generation=gen, offset=off,
                   sector=sector, flags=flags, error=error, original_sha256=digest.hex())
        row.update({name: bool(flags & (1 << bit)) for bit, name in enumerate(FLAGS)})
        # Bits 0..6 are a prefix of completed steps. The writeback evidence
        # is independent, and missing evidence says nothing about completion.
        steps = flags & 127
        check(flags < 1 << len(FLAGS) and steps and not steps & (steps + 1)
              and (not row["before_sync"] or row["writeback_hint"])
              and (not row["acked"] or not error)
              and (not row["sent"] or row["acked"] or error),
              "contradictory discard flags or error")
        image.append(offset(gpa // PAGE) // PAGE)
        rows.append(row)
    return rows, image


def _source(root, row):
    """Look up ext4 independently of the optional guest writeback sector."""
    row.update(source_match=None, source_sha256=None, source_binding=None,
               source_generation=None, source_offset=None, sector_match=None)
    try:
        src = root.resolve((row["ino"], row["igen"], row["index"]))
    except KeyError as exc:
        # Unshared sources can appear in the published tree without a binding.
        if not isinstance(exc.args[0], int) or exc.args[0] in root.bindings:
            raise
        return
    if src is None:
        return
    *identity, relative, bid, gen = src
    matches = [(slot, b) for slot, b in root.bindings.items()
               if (list(b["identity"]), b["binding"], b["generation"]) == (identity, bid, gen)]
    if len(matches) != 1:
        return
    slot, binding = matches[0]
    absolute = binding["offset"] + relative
    body = os.pread(root.fd["sources", slot], PAGE, relative)
    check(len(body) == PAGE, "short sealed page")
    digest = sha256(body).hexdigest()
    if row["sector"] is not None:
        row["sector_match"] = all(root.sector(row["sector"] + i) == (slot, relative + 512*i)
                                  for i in range(8))
    same = ((bid, gen, absolute, digest) ==
            (row["binding"], row["generation"], row["offset"], row["original_sha256"]))
    row.update(source_binding=bid, source_generation=gen, source_offset=absolute,
               source_sha256=digest, source_match=same and row["sector_match"] is not False)


def _layer(directory, descriptor, requested):
    """Verify one committed layer and hash only the requested payload pages."""
    digest, size = descriptor["digest"], descriptor["size"]
    check(re.fullmatch("sha256:[a-f0-9]{64}", digest) and type(size) is int
          and size >= 2 * PAGE and size % PAGE == 0, "invalid RAM descriptor")
    path = directory / (digest.replace(":", "_") + ".overlaybd.commit")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(fd)
        check(stat.S_ISREG(before.st_mode) and before.st_size == size, "invalid RAM file or size")
        with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as mem:
            check("sha256:" + sha256(mem).hexdigest() == digest, "RAM layer digest mismatch")
            pages, zeros = ram._layout(mem, requested)
            result = {p: ("zero", ZERO_HASH) for p in zeros}
            for page in requested:
                if page in pages:
                    pos = pages[page] * PAGE
                    result[page] = "payload", sha256(mem[pos:pos + PAGE]).hexdigest()
        after = path.lstat()
        check(os.path.samestat(before, after) and after.st_size == size
              and before.st_mtime_ns == after.st_mtime_ns and before.st_ctime_ns == after.st_ctime_ns,
              "RAM layer changed during inspection")
    return result


def _content(digest, row):
    if digest is None:
        return "unknown"
    if digest == ZERO_HASH:
        return "zeros"
    if row["reused"] and digest == GUARD_HASH:
        return "sentinel"
    return "target" if digest == row["original_sha256"] else "other"


def inspect(bundle: Path, save: dict, export: list, raw: bytes, stride: int) -> list[dict]:
    """Compare ram.capture's pause ranges against the committed RAM chain.

    A top-layer hole exports no bytes even if the parent contains the target.
    For a matching payload of ambiguous origin, ram_target_bytes stays null.
    The discard marker covers both direct and ordinary page reports.
    """
    rows, image = _decode(raw, stride)
    if not rows:
        return []
    with closing(SourceRoot(bundle, save["dax"]["capture"]["bindings"])) as root:
        for row in rows:
            _source(root, row)
    layers = save["ram_layers"]
    check(layers, "no committed RAM")
    directory = (bundle.parents[2] / "managed-layers").absolute()
    check(directory.resolve(strict=True) == directory, "redirected RAM directory")
    occurrences = Counter(image)
    requested = sorted(occurrences)
    parent = {}
    for layer in layers[:-1]:
        parent.update(_layer(directory, layer, requested))
    current = _layer(directory, layers[-1], requested)
    starts = [lo for lo, _, _, _ in export]
    for row, page in zip(rows, image, strict=True):
        idx = bisect_right(starts, page) - 1
        pause, discarded = "hole", None
        if idx >= 0 and page < export[idx][1]:
            _, _, zero, discarded = export[idx]
            pause = "zero" if zero else "payload"
        previous, old = parent.get(page, ("hole", None))
        record, digest = current.get(page, ("hole", None))
        check(pause == record, "pause RAM export disagrees with committed layer")
        visible = old if record == "hole" else digest
        same = record == "payload" and digest == row["original_sha256"]
        ambiguous = occurrences[page] > 1 or digest == ZERO_HASH or row["reused"] and digest == GUARD_HASH
        row.update(ram_range=pause, ram_discarded=discarded, ram_record=record,
                   ram_parent=previous, ram_parent_content=_content(old, row),
                   ram_content=_content(visible, row), ram_sha256=visible,
                   ram_export_bytes=PAGE * (record == "payload"),
                   ram_target_bytes=None if same and ambiguous else PAGE * same,
                   sampled_location_count=occurrences[page],
                   sentinel_ok=(row["verified"] and record == "payload" and digest == GUARD_HASH
                                and discarded is True) if row["reused"] else None)
    return rows
