"""Collect private ext4 event streams on the recorded W diagnostic paths."""
from contextlib import ExitStack
from hashlib import sha256
import json
import threading

from evaluation.setup.next_build import BUILD
from evaluation.workloads.runner.events import canonical, check
from .probes import stream
from .probes.records import frozen_record
from .run import Observe, python

MODULE = BUILD / "probe/ownership.ko"

# Only after application verification. The identity is local to this guest
# lineage. Never use inode numbers from another invocation of the fragment.
PYC = """
import fcntl, glob, os, struct
for path in sorted(glob.glob('/testbed/tests/migrations/__pycache__/test_optimizer.*.pyc')):
    with open(path, 'rb', buffering=0) as f:
        s = os.fstat(f.fileno())
        generation, = struct.unpack('I', fcntl.ioctl(f, 0x80087601, bytes(8))[:4])
        files.append(dict(ino=s.st_ino, igen=generation, size=s.st_size))
"""


class Capture:
    """One consumer per VMM. The foreground reads only the producer cursor."""

    def __init__(self, p, pages, cursor, marker, *, gib=8):
        from host_sandbox_monitor import identity

        binding = p.b.session.binding
        vm = binding.resolve(p.sid)
        check(binding.owned(vm["pid"]), "not an owned VMM")
        proc = binding.proc_root / str(vm["pid"])
        self.path = p.e.out / (p.name + ".events")
        check(all(stream.offset(i) < gib * stream.GIB for i in pages), "ring outside guest RAM")
        self.ring = stream.Stream(proc, pages, stream.regions(vm, gib=gib), cursor, self.path)
        self.stop = threading.Event()
        self.digest = sha256()
        self.error = None
        self.meta = dict(branch=p.name, parent=p.parent, start=cursor, before_save=None,
                         cut=None, ops=[], pyc=[], missed=None)
        try:
            check(identity(vm["pid"], binding.proc_root)["start_ticks"] == vm["start_ticks"]
                  and binding.owned(vm["pid"]), "lost owned VMM")
            # Read the ring only after the open descriptors have been checked.
            self.ring.head()
            if marker is not None:
                # The saving VM can resume and append events after the snapshot.
                # Check the inherited record itself before consuming the new tail.
                size = stream.RECORD.size
                page, off = divmod((cursor - 1) % self.ring.rows * size, stream.PAGE)
                previous = stream.read_at(self.ring.mem.fileno(), self.ring.addr[1 + page] + off, size)
                check(marker == previous and cursor <= self.ring.head() < cursor + self.ring.rows,
                      "missing inherited freeze marker or overwritten ring")
            self.worker = threading.Thread(target=self.collect, name="ownership-" + p.name)
            self.worker.start()
        except BaseException:
            self.ring.close()
            raise

    def collect(self):
        try:
            while not self.stop.is_set():
                data = self.ring.drain()
                if data:
                    self.digest.update(data)
                else:
                    self.stop.wait(0.005)
        except Exception as exc:
            self.error = exc

    def head(self):
        if self.error:
            raise self.error
        return self.ring.head()

    def close(self):
        self.stop.set()
        self.worker.join()
        try:
            self.head()
            self.digest.update(self.ring.drain())
            self.meta.update(end=self.ring.cursor, sha256=self.digest.hexdigest())
        finally:
            self.ring.close()
        check(self.path.stat().st_size == (self.meta["end"] - self.meta["start"]) * stream.RECORD.size,
              "incomplete event archive")


class FileEvents(Observe):
    """Collect the same event format with or without W's handoff samples."""

    def __init__(self, app, arm, diagnostic, *, module=MODULE, rows=stream.ROWS):
        super().__init__(app, arm, diagnostic)
        self.active, self.frozen = {}, {}
        self.module, self.rows = module, rows
        self.module_digest = sha256(module.read_bytes()).hexdigest()

    async def start(self, p):
        await super().start(p)
        await self.start_stream(p)

    async def start_stream(self, p, *, gib=8):
        if p.parent:
            cursor, marker, pages = self.frozen[p.parent]
        else:
            pages = await stream.install(p.b, p.sid, module=self.module, rows=self.rows)
            check(sha256(self.module.read_bytes()).hexdigest() == self.module_digest, "probe changed")
            cursor, marker = 0, None
        self.active[p.name] = Capture(p, pages, cursor, marker, gib=gib)

    # The engine calls these hooks for commands only. WAIT, guest probes
    # and post-application checks stay outside the half-open action windows.
    async def before(self, p, op, row):
        cap = self.active[p.name]
        cap.meta["ops"].append(dict(index=row["index"], event_id=row["event_id"],
                                    kind=op["kind"], start=cap.head()))

    async def after(self, p, op, row, result):
        cap = self.active[p.name]
        cap.meta["ops"][-1]["end"] = cap.head()

    def before_save(self, p):
        cap = self.active[p.name]
        cap.meta["before_save"] = cap.head()

    async def retire(self, p):
        await super().retire(p)
        code = "import json\nfiles = []\n"
        if p.name in ("g2r0", "g2r1"):
            code += PYC
        code += "print(json.dumps([int(open('/proc/idax_observe').readline()), files]))"
        missed, files = json.loads(await python(p, code))
        self.finish_stream(p, missed, files)

    def finish_stream(self, p, missed, files):
        cap = self.active.pop(p.name)
        cap.close()
        meta = cap.meta
        meta.update(missed=missed, pyc=files, module_sha256=self.module_digest)
        if p.name in p.e.saves:
            cut, marker = frozen_record(cap.path, meta)
            self.frozen[p.name] = cut, marker, cap.ring.pages
            meta["cut"] = cut
        cap.path.with_suffix(".json").write_bytes(canonical(meta) + b"\n")
        check(not missed, "missed ownership probes")

    async def close(self):
        # Engine.run calls this on error before releasing its VMs.
        with ExitStack() as cleanup:
            while self.active:
                _, cap = self.active.popitem()
                cleanup.callback(cap.close)


class Ownership(FileEvents):
    def __init__(self, app):
        super().__init__(app, "W", True)
