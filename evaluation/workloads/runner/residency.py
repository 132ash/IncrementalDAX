"""Observe and optionally advise only sealed IDAX body pages, after owner exit."""

import ctypes
import json
import os
import stat
from time import monotonic_ns


def cache_state(fd):
    # Linux cachestat for the whole pinned file. No data read or new mapping.
    bounds = (ctypes.c_uint64 * 2)(0, 0)
    values = (ctypes.c_uint64 * 5)()
    libc = ctypes.CDLL(None, use_errno=True)
    if os.uname().machine != "x86_64" or libc.syscall(451, fd, bounds, values, 0) != 0:
        return None
    return dict(zip(("resident", "dirty", "writeback", "evicted", "recent"), values))


def advise(fd, enable):
    before = cache_state(fd)
    eligible = before is not None and not (before["dirty"] or before["writeback"])
    if enable and eligible and before["resident"]:
        # Filemap's nonblocking invalidation leaves mapped and pinned pages alone.
        # Never punch a hole, invalidate a guest mapping or drop an index reference.
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    after = cache_state(fd)
    return dict(
        eligible_pages=before["resident"] if eligible else 0,
        before=before,
        after=after,
        decrease_pages=before["resident"] - after["resident"] if before and after else None,
    )


def sealed(directory, capture, enable=False, busy=()):
    """The caller has already checked the published root, guest ack and snapshot ID."""
    tick = monotonic_ns()
    sources = json.loads((directory / "root.json").read_bytes())["sources"]
    result = []
    for row in capture["sources"]:
        slot = row["slot"]
        if slot == 0:
            continue
        source = sources[slot]
        name = "source-{}-{}".format(*row["identity"])
        if str(directory / name) != source["path"]:
            raise ValueError("source escaped the committed bundle")
        fd = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o222
                or [info.st_dev, info.st_ino] != row["identity"]
                or info.st_size != row["bytes"]
            ):
                raise ValueError("changed sealed body")
            reader = tuple(row["identity"]) in busy
            record = advise(fd, enable and not reader)
            result.append(dict(record, slot=slot, identity=row["identity"], reader=reader))
        finally:
            os.close(fd)
    return dict(enabled=enable, sources=result, elapsed_ns=monotonic_ns() - tick)


def ram_state(repository, layers):
    """Snapshot file residency only. Restored ublk and VMM pages are separate."""
    result = []
    for layer in layers:
        name = layer["digest"].replace(":", "_") + ".overlaybd.commit"
        if os.path.basename(name) != name:
            raise ValueError("invalid RAM layer name")
        path = repository / "managed-layers" / name
        if not path.is_file():
            result.append(None)
            continue
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            result.append(cache_state(fd))
        finally:
            os.close(fd)
    return result
