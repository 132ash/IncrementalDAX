"""Negative control-plane tests against the running VMM, before guest publish."""
import fcntl
import os
from pathlib import Path

from bindings import CAPACITY, MAX_BINDINGS, BindingManager
from qmp import QMPError


def rejected(action, kind):
    try:
        action()
    except kind:
        return
    raise AssertionError("invalid request unexpectedly accepted")


def check(qmp, manifest, work):
    before = qmp.execute("x-query-idax")
    e = manifest["extents"][0]
    b = before[0]

    def request(changes, writable=False):
        if writable:
            path = work / "writable-fd"
            path.write_bytes(b"W" * 4096)
            fd = os.open(path, os.O_RDWR)
            path.chmod(0o444)  # retain the old writable descriptor deliberately
        else:
            fd = os.open(e["path"], os.O_RDONLY)
        try:
            with (Path(manifest["catalog"]) / "leases" / str(e["page"]["layer"])).open("a+") as lease:
                fcntl.flock(lease, fcntl.LOCK_SH)
                qmp.execute("getfd", {"fdname": "negative-source"}, fd)
                qmp.execute("getfd", {"fdname": "negative-lease"}, lease.fileno())
                args = {key: b[key] for key in ("index", "generation", "layer", "offset", "length", "file-offset")}
                args.update({"fdname": "negative-source", "lease-fdname": "negative-lease"})
                args.update(changes)
                qmp.execute("x-idax-bind", args)
        finally:
            os.close(fd)

    request({})  # exact duplicate bind is acknowledged without an extra mapping
    cases = [
        {"index": MAX_BINDINGS},
        {"offset": CAPACITY, "length": 4096},
        {"offset": 1},
        {"file-offset": 1},
        {"length": 0},
        {"generation": 0},
        {"file-offset": Path(e["path"]).stat().st_size},
        {"index": len(before), "generation": 1, "length": 4096},  # address overlap
        {"generation": b["generation"] + 1},  # an occupied record cannot be rebound
    ]
    for change in cases:
        rejected(lambda: request(change), QMPError)
    rejected(lambda: request({"length": 4096}, writable=True), QMPError)
    assert qmp.execute("x-query-idax") == before

    # These exhaust the allocator without consuming large guest resources.
    manager = BindingManager(qmp)
    manager.bindings = [{"index": 0, "offset": 0, "length": CAPACITY}]
    rejected(lambda: manager._allocate(4096), ValueError)
    manager.bindings = [{"index": i, "offset": i * 4096, "length": 4096}
                        for i in range(MAX_BINDINGS)]
    rejected(lambda: manager._allocate(4096), ValueError)

    # Fail after one new range was bound. publish() must unbind that range and
    # leave all previously published bindings intact.
    manager = BindingManager(qmp)
    created = []

    def fail_second(m, extent, *args, **kwargs):
        if created:
            raise ValueError("injected second-range failure")
        # Use an authorized subset but place it independently of old ranges.
        try:
            index = MAX_BINDINGS - 1
            offset = max(v["offset"] + v["length"] for v in before)
            request({"index": index, "generation": 1, "offset": offset, "length": 4096})
        finally:
            manager.bindings = qmp.execute("x-query-idax")
        new = next(v for v in manager.bindings if v["index"] == index)
        created.append(new)
        return new, offset

    manager.bind = fail_second
    rejected(lambda: manager.publish(manifest), ValueError)
    assert qmp.execute("x-query-idax") == before
    print(f"A9_HOST_NEGATIVE_PASS cases={len(cases) + 5}", flush=True)
