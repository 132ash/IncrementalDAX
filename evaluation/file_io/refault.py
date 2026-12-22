"""Separate 4 MiB diagnostic. No cache advice or failure injection during graph replay."""
from contextlib import ExitStack, nullcontext
import ctypes
import errno
from hashlib import sha256
import json
import mmap
import os
from pathlib import Path
import random
import stat

from evaluation.checkpoint.lifecycle import shared_observation
from evaluation.checkpoint.run import python
from evaluation.workloads.runner.backends import READ_MODES
from evaluation.workloads.runner.events import check, canonical
from .account import pages
from .guest import FILE, P

ORDERS = ("pread", "mmap", "shuffle")


def page_order(order):
    check(order in ORDERS, "unexpected order")
    ids = list(range(1024))
    if order == "shuffle":
        random.Random(19).shuffle(ids)
    return ids


READ = """
import hashlib, json, mmap, os, time
order = %r
fd = os.open(%r, os.O_RDONLY)
assert os.fstat(fd).st_size == 4194304
ids = %r
data = [None] * len(ids)
view = mmap.mmap(fd, 0, access=mmap.ACCESS_READ) if order == 'mmap' else None
clock = time.monotonic_ns
%sstart = clock()
for j, i in enumerate(ids):
    off = i * 4096
    data[i] = view[off:off+4096] if view else os.pread(fd,4096,off)
    if not j:
        first = clock()
end = clock()
assert all(len(b)==4096 for b in data)
digest = [hashlib.sha256(b''.join(data[a:b])).hexdigest() for a,b in ((0,256),(256,768),(768,1024))]
print(json.dumps(dict(first_ns=first-start, elapsed_ns=end-start, hashes=digest%s)))
"""


def read_command(order, fast):
    """Sample optional guest counters outside the instrumented scan only."""
    counters = """
def read_counts():
    with open('/sys/module/native_cache/parameters/standard_read_counts') as f:
        values = list(map(int, f.read().split()))
    assert len(values) == 3
    return values
initial_counts = read_counts()
"""
    fields = ", read_counts=[x-y for x,y in zip(read_counts(),initial_counts)]"
    return READ % (order, FILE + "tiny", page_order(order), counters if fast else "", fields if fast else "")


async def wrong_generation(engine):
    """Substitute only this diagnostic root's metadata between waves, keeping the original inode."""
    b = engine.backend
    bundle = engine.bundle("writer")
    check(not b.live and bundle.resolve().is_relative_to(b.session.output) and not bundle.is_symlink(),
          "failure injection requires a private stopped writer")
    meta = bundle / "idax.json"
    original = meta.read_bytes()
    saved = json.loads(original)
    bindings = saved["bindings"]
    body = engine.saves["writer"]["dax"]["capture"]["previous_upper"]["data"]["identity"]
    binding, = [r for r in bindings if [r["device"], r["inode"]] == body]
    binding["generation"] += 1
    roots = set(bundle.parent.parent.iterdir())
    backup = engine.out / "original-idax.json"
    replacement = engine.out / "wrong-idax.json"
    with replacement.open("xb") as stream:
        stream.write(canonical(saved))
    replacement.chmod(0o444)
    os.link(meta, backup, follow_symlinks=False)
    try:
        replacement.replace(meta)
        failed = await b.command("start", "-d", "--timeout", "300", engine.handles["writer"], check=False)
    finally:
        backup.replace(meta)
    check(meta.read_bytes() == original, "lost original recovery metadata")
    (engine.out / "rejection.json").write_bytes(canonical(failed))
    check(failed["exit_code"] and not failed["stdout"].strip() and roots == set(bundle.parent.parent.iterdir()),
          "unexpected publication or success after stale binding")
    check("stale" in failed["stderr"].lower() or "os error 116" in failed["stderr"].lower(),
          "failure lacks stale generation evidence")


def open_sources(engine, stack):
    cap = engine.saves["writer"]["dax"]["capture"]
    runs = engine.probe.info["writer"]["sources"]["tiny"]
    keys = [key for _, key, _ in pages(runs, cap["bindings"])]
    check(len(keys) == len(set(keys)) == 1024 and None not in keys, "expected distinct aligned pages")
    files = {}
    for s in cap["sources"]:
        dev, ino = s["identity"]
        if (dev, ino) not in {k[:2] for k in keys}:
            continue
        check(s["slot"] > 0, "refuse cache advice on shared base")
        fd = os.open(engine.bundle("writer") / f"source-{dev}-{ino}", os.O_RDONLY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        st = os.fstat(fd)
        check(stat.S_ISREG(st.st_mode) and not st.st_mode & 0o222 and
              (st.st_dev, st.st_ino, st.st_size) == (dev, ino, s["bytes"]), "unexpected sealed source")
        files[dev, ino] = fd
    return cap, files, keys


def residency(files, keys, evict=False):
    """mincore does not read the data. Only advise the fixture's own page offsets."""
    libc = ctypes.CDLL(None, use_errno=True)
    found = set()
    for identity, fd in files.items():
        selected = [(i, off) for i, (dev, ino, off) in enumerate(keys) if (dev, ino) == identity]
        if evict:
            for _, pos in selected:
                os.posix_fadvise(fd, pos, P, os.POSIX_FADV_DONTNEED)
        size = os.fstat(fd).st_size
        with mmap.mmap(fd, 0, access=mmap.ACCESS_COPY) as view:
            vec = (ctypes.c_ubyte * ((size + P - 1) // P))()
            addr = ctypes.addressof(ctypes.c_char.from_buffer(view))
            if libc.mincore(ctypes.c_void_p(addr), ctypes.c_size_t(size), vec):
                raise OSError(ctypes.get_errno(), "mincore")
            found.update(i for i, pos in selected if vec[pos // P] & 1)
    return sorted(found)


def reclaim(group, inode, files, keys):
    """Bound retries by actual remaining target residency, outside both read windows."""
    attempts = []
    for _ in range(3):
        check(group.stat().st_ino == inode and group.name.startswith("asb-eval-"),
              "wrong reclaim cgroup")
        size = int(dict(r.split() for r in (group / "memory.stat").read_text().splitlines())["file"])
        row = dict(reclaim_request=min(size, 2 << 30))
        try:
            (group / "memory.reclaim").write_text(f'{row["reclaim_request"]} swappiness=0')
        except OSError as exc:
            if exc.errno != errno.EAGAIN:
                raise
            row["reclaim_errno"] = exc.errno
        row["after"] = residency(files, keys, evict=True)
        attempts.append(row)
        if not row["after"]:
            break
    return attempts


def window(p):
    from page_chain_audit import control
    vm = p.b.session.binding.resolve(p.sid)
    pid = vm["pid"]
    check(p.b.session.binding.owned(pid), "lost read diagnostic VMM")
    proc = Path("/proc", str(pid))
    stats = control(proc / "cwd/idax.sock", {"op": "query", "host_stats": True})["stats"]
    data = {k: stats[k] for k in ("standard", "bytes", "failed", "stalled")}
    data["private"] = sum(stats["private"])
    data["read_bytes"] = int(dict(r.split() for r in (proc / "io").read_text().splitlines())["read_bytes:"])
    debug = list(Path("/sys/kernel/debug/kvm").glob(f"{pid}-*"))
    if len(debug) == 1:
        for k in ("pf_taken", "pf_fixed", "mmio_exits"):
            if (debug[0] / k).exists():
                data[k] = int((debug[0] / k).read_text())
    return data


def advice_window(p, action):
    from page_chain_audit import control

    vm = p.b.session.binding.resolve(p.sid)
    check(p.b.session.binding.owned(vm["pid"]), "lost advice reader")
    reply = control(Path("/proc", str(vm["pid"]), "cwd/idax.sock"),
                    {"op": "query", "advice_trace": action})
    if action == "begin":
        check(reply["tracing"], "advice capture unavailable")
    else:
        check(not reply["lost"] and isinstance(reply["events"], list), "incomplete advice trace")
        return reply


async def read_pair(engine, paths):
    order = paths[0].name[:-1]
    check(order in (*ORDERS, "held") and paths[1].name == order + "R", "invalid pair")
    d = engine.probe
    trace = engine.graph.get("ept")
    candidate = engine.backend.session.target.get("standard_prefault")
    fast = trace and candidate in READ_MODES
    if trace:
        from .ept import violations
        runs = d.info["writer"]["sources"]["tiny"]
    with ExitStack() as stack:
        cap, files, keys = open_sources(engine, stack)
        record = dict(before=residency(files, keys))
        for phase in ("initial", "reread"):
            for p in paths:
                command = read_command(order, fast) if order != "held" else ""
                if trace:
                    command = ("assert open('/sys/module/native_cache/parameters/demand_batch').read().strip() == "
                               + repr(engine.graph["demand_batch"]) + "\n" + command)
                with violations(p, runs, cap, observe_policy=fast) if trace else nullcontext({}) as counts:
                    if candidate and trace:
                        advice_window(p, "begin")
                    before = window(p)
                    ring = d.active[p.name]
                    start = ring.head()
                    if order == "held":
                        from .held import read
                        value = await read(p, phase)
                    else:
                        value = json.loads(await python(p, command))
                    stop = ring.head()
                    check(value["hashes"] == d.refs["tiny", "page"]["hashes"], "wrong refault version")
                    delta = {k: v - before[k] for k, v in window(p).items()}
                extra = {"advice_trace": advice_window(p, "end")} if candidate and trace else {}
                delta.update(counts)
                if fast and order != "held":
                    keys_read = ("already_present", "single_resolve", "short_skipped")
                    delta.update(zip(keys_read, value.pop("read_counts"), strict=True))
                check(min(delta.values()) >= 0, "window counters reset")
                record[p.name + phase] = dict(value, start=start, stop=stop, delta=delta, **extra,
                                               resident=residency(files, keys))
            record[phase] = shared_observation(paths, cap)
            if phase == "initial":
                # Reclaim only file pages charged to this disposable service.
                group = engine.backend.session.cgroup
                attempts = reclaim(group, engine.backend.session.created_cgroup[1], files, keys)
                record.update(attempts[-1], attempts=attempts)
                record["reclaimed"] = shared_observation(paths, cap)
        if order == "held" and candidate and candidate != "hints":
            from .bounds import exercise
            record["bounds"] = await exercise(paths[0], d.refs["tiny", "page"]["hashes"])
        (engine.out / (order + ".read")).write_bytes(canonical(record))
