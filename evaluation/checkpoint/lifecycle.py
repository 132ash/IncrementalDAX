"""File, device and frozen-root observations on the normal C fragments."""
from contextlib import closing
from hashlib import sha256
import json
import mmap
import os
from pathlib import Path
import re
import struct

from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.source_trace import SourceTrace
from evaluation.setup.next_build import BUILD
from .ownership import FileEvents, MODULE
from .probes.sources import SourceRoot, integer
from .probes.stream import MASK, PAGE, PRESENT, RECORD, ROWS, read_at
from .run import FILES, VERSIONS, python


MAP_HEADER = re.compile(
    r"^([0-9a-f]+)-([0-9a-f]+)\s+([rwxps-]{4})\s+([0-9a-f]+)\s+"
    r"([0-9a-f]+):([0-9a-f]+)\s+(\d+)(?:\s+(.*))?$"
)


def mapping_line(line):
    """Parse a procfs maps header without splitting a pathname containing spaces."""
    match = MAP_HEADER.match(line)
    if not match:
        return None
    start, end, perms, offset, major, minor, inode, name = match.groups()
    return dict(start=int(start, 16), end=int(end, 16), permissions=perms, offset=int(offset, 16),
                device=os.makedev(int(major, 16), int(minor, 16)), inode=int(inode), mapping_path=name or "")


def allocation(root):
    """Read the primary ext4 block bitmaps, never infer free from an uninitialized group."""
    sb = root.block(0)[1024:]
    count = integer(sb, 4) | (integer(sb, 336) << 32)
    per_group = integer(sb, 32)
    check(integer(sb, 20) == 0 and integer(sb, 28) == 2 and not integer(sb, 100) & 512
          and 0 < per_group <= PAGE * 8 and per_group % 8 == 0 and count > 0,
          "requires 4 KiB ext4 without bigalloc")
    groups = []
    for g in range((count + per_group - 1) // per_group):
        page, off = divmod(g * root.dsize, PAGE)
        desc = root.block(1 + page)[off:off + root.dsize]
        if integer(desc, 18, 2) & 2:  # EXT4_BG_BLOCK_UNINIT
            groups.append(None)
            continue
        block = integer(desc, 0) | (integer(desc, 32) << 32)
        check(0 < block < count, "invalid bitmap block")
        data = root.block(block)[:per_group // 8]
        free = integer(desc, 12, 2) | (integer(desc, 44, 2) << 16)
        check(int.from_bytes(data, "little").bit_count() + free == per_group,
              "bitmap and group free count disagree")
        groups.append(data.hex())
    return dict(blocks=count, per_group=per_group, groups=groups, journal=bool(integer(sb, 92) & 4))


class FileTrace(SourceTrace):
    """After owner exit, join just the observed file generations to frozen metadata."""

    def before(self, engine, saves):
        super().before(engine, saves)
        for name, saved in self.wave["saved"].items():
            meta = json.loads((engine.out / (name + ".json")).read_bytes())
            with (engine.out / (name + ".events")).open("rb") as f, mmap.mmap(
                    f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                check(sha256(data).hexdigest() == meta["sha256"], "changed event file")
                end = (meta["cut"] - meta["start"]) * RECORD.size
                keys = {(ino, gen) for _, _, ino, gen, _, kind in RECORD.iter_unpack(memoryview(data)[:end])
                        if kind == ord("W")}
            capture = engine.saves[name]["dax"]["capture"]
            with closing(SourceRoot(engine.bundle(name), capture["bindings"])) as root:
                layout = allocation(root)
                check(layout["blocks"] * PAGE <= saved["image_bytes"], "filesystem exceeds image")
                layout["files"] = [[ino, gen, *root.inode(ino, gen)] for ino, gen in sorted(keys)]
            raw = canonical(layout)
            (self.out / (name + ".ext4")).write_bytes(raw)
            saved["ext4_sha256"] = sha256(raw).hexdigest()


# Device and mount identity are checked independently of the file event stream.
GUEST = """
import json, os
from pathlib import Path
disk = Path('/sys/block/vdb')
params = Path('/sys/module/native_cache/parameters')
st = os.stat('/dev/vdb').st_rdev
dev = '%d:%d' % (os.major(st), os.minor(st))
assert dev == (disk/'dev').read_text().strip()
mounts = [s.split() for s in open('/proc/self/mountinfo') if s.split()[2] == dev]
opts = {r[-1] for r in mounts if r[-3] == 'ext4'}
stat = (disk/'stat').read_text().split()
flags = {k:(params/k).read_text().strip() for k in
         ('full_overwrite','count_writes','discard_handoff','handoff_mode','discard_sample')}
print(json.dumps(dict(dev=dev, mounts=sorted(opts), flags=flags,
    writes=list(map(int,(params/'write_counts').read_text().split())),
    limit=int((disk/'queue/discard_max_bytes').read_text()), discards=int(stat[11]), sectors=int(stat[13]))))
"""


async def counters(p):
    guest = json.loads(await python(p, GUEST))
    vm, = [v for v in p.b.vm_evidence if v["sandbox_id"] == p.vm]
    disk = Path("/sys/block") / Path(vm["device"]).name
    seq = p.b.root_io(p.sid)["diskseq"]
    stats = (disk / "stat").read_text().split()
    host = dict(diskseq=seq, limit=int((disk / "queue/discard_max_bytes").read_text()),
                discards=int(stats[11]), sectors=int(stats[13]))
    check(seq == p.b.root_io(p.sid)["diskseq"], "changed ublk generation")
    check(guest["flags"] == dict(full_overwrite="Y", count_writes="Y", discard_handoff="N",
                                 handoff_mode="0", discard_sample="0"), "unexpected C readback")
    return dict(guest=guest, host=host)


def resident(p, sources):
    """Only file-backed read-only source VMAs in this owned VMM. No faulting reads."""
    from host_sandbox_monitor import identity
    binding = p.b.session.binding
    vm = binding.resolve(p.sid)
    pid = vm["pid"]
    proc = binding.proc_root / str(pid)

    def mappings():
        check(binding.owned(pid) and identity(pid, binding.proc_root)["start_ticks"] == vm["start_ticks"],
              "lost diagnostic reader")
        return [r for line in (proc / "maps").read_text().splitlines()
                if (r := mapping_line(line)) and (r["device"], r["inode"]) in sources
                and r["permissions"] == "r--p"]

    before = mappings()
    pages = {}
    with (proc / "pagemap").open("rb", buffering=0) as pm:
        for r in before:
            size = (r["end"] - r["start"]) // PAGE
            raw = read_at(pm.fileno(), r["start"] // PAGE * 8, size * 8)
            for i, (entry,) in enumerate(struct.iter_unpack("<Q", raw)):
                if entry & PRESENT and entry & (1 << 61):
                    key = (r["device"], r["inode"], r["offset"] + i * PAGE)
                    check(entry & MASK and pages.setdefault(key, entry & MASK) == entry & MASK,
                          "hidden or ambiguous PFN")
    check(before == mappings(), "source VMA changed")
    return pages


def shared_observation(paths, capture):
    sources = {tuple(s["identity"]) for s in capture["sources"] if s["slot"]}
    observations = [[resident(p, sources) for p in paths] for _ in range(3)]
    stable = []
    for samples in zip(*observations):
        same = {k: v for k, v in samples[0].items() if all(d.get(k) == v for d in samples)}
        stable.append(same)
    return [[*k, stable[0].get(k), stable[1].get(k)] for k in sorted(stable[0].keys() | stable[1].keys())]


# Only on a disposable diagnostic descendant after every original verdict.
REPLACEMENT = """
import mmap, os, tempfile
with tempfile.TemporaryDirectory(dir='/testbed') as d:
    a, b, c = [d+'/'+s for s in ('a', 'b', 'c')]
    with open(a, 'w+b', buffering=0) as old:
        assert old.write(b'x'*8192) == 8192
        os.link(a, b)
        with mmap.mmap(old.fileno(), 8192, access=mmap.ACCESS_READ) as mapping:
            with open(c, 'w+b', buffering=0) as new:
                assert new.write(b'y'*8192) == 8192
                os.replace(c, a)
                assert mapping[:] == os.pread(old.fileno(),8192,0) == open(b,'rb').read() == b'x'*8192
                os.unlink(b)
                assert mapping[:] == b'x'*8192
                new.truncate(2016)
                new.truncate(8192)
                try:
                    os.pwrite(new.fileno(), b'bad', -1)
                    raise AssertionError()
                except OSError:
                    pass
                assert os.pwrite(new.fileno(), b'z'*64, 4000) == 64
                assert open(a, 'rb').read() == b'y'*2016 + bytes(1984) + b'z'*64 + bytes(4128)
                assert mapping[:] == os.pread(old.fileno(),8192,0) == b'x'*8192
print('ok')
"""


class Lifecycle(FileEvents):
    def __init__(self, app, *, probe_dir=None):
        large = app == "ruff"
        super().__init__(app, "C", False, rows=2 * ROWS if large else ROWS,
                         module=(probe_dir / ("lifecycle.ko" if large else "ownership.ko") if probe_dir
                                 else BUILD / "lifecycle/lifecycle.ko" if large else MODULE))
        self.flags["count_writes"] = "Y"

    async def start(self, p):
        await super().start(p)
        self.active[p.name].meta["devices_start"] = await counters(p)
        if self.app == "django" and p.name == "audit":
            self.views[p.name] = json.loads(await python(p, VERSIONS))
            if "version_mode" in p.b.session.target:
                self.views["replacement"] = await python(p, REPLACEMENT)
                check(self.views["replacement"] == "ok", "failed truncate/replace diagnostic")

    async def retire(self, p):
        self.active[p.name].meta["devices_end"] = await counters(p)
        await super().retire(p)

    async def siblings(self, paths):
        left, right = paths
        check(left.parent == right.parent == "g1r2", "different diagnostic roots")
        capture = left.e.saves[left.parent]["dax"]["capture"]
        raw = canonical(shared_observation(paths, capture))
        (left.e.out / "siblings.json").write_bytes(raw)
        self.views["pfn_sha256"] = sha256(raw).hexdigest()
        # Post-application only. Resolve the actual versions first, then use
        # the existing independent file and O_DIRECT block checks in Trial.
        files = json.loads(await python(left, f"""
import fcntl, json, os, struct
os.chdir('/testbed')
out = []
for name in {FILES!r}:
    with open(name,'rb') as f:
        gen, = struct.unpack('I',fcntl.ioctl(f,0x80087601,bytes(8))[:4])
        out.append([os.fstat(f.fileno()).st_ino,gen])
print(json.dumps(out))"""))
        pages = []
        with closing(SourceRoot(left.e.bundle(left.parent), capture["bindings"])) as root:
            for ino, gen in files:
                source = root.resolve((ino, gen, 0))
                if not source:
                    continue
                _, spans = root.inode(ino, gen)
                sector = spans[0][2] * 8
                slot, off = root.sector(sector)
                check(spans[0][0] == 0 and off == source[2], "first page not contiguous")
                digest = sha256(read_at(root.fd["sources", slot], off, PAGE)).hexdigest()
                pages.append(dict(ino=ino, igen=gen, index=0, sector=sector, source_match=True,
                                  original_sha256=digest))
        self.samples[left.parent] = dict(pages=pages)


def changed_inodes(root, blocks):
    """Inspect allocated records in incremental inode-table pages, without a guest walk."""
    sb = root.block(0)[1024:]
    count, first = integer(sb, 0), integer(sb, 84)
    per_page = PAGE // root.isize
    check(0 < root.ipg <= PAGE * 8 and root.ipg % per_page == 0, "bad inode group")
    for g in range((count + root.ipg - 1) // root.ipg):
        page, off = divmod(g * root.dsize, PAGE)
        desc = root.block(1 + page)[off:off + root.dsize]
        if integer(desc, 18, 2) & 1:
            continue
        bitmap = integer(desc, 4) | (integer(desc, 36) << 32)
        table = integer(desc, 8) | (integer(desc, 40) << 32)
        check(0 < bitmap < blocks and 0 < table <= blocks - root.ipg // per_page,
              "invalid inode table")
        bits = int.from_bytes(root.block(bitmap)[:root.ipg // 8], "little")
        index = 0
        while bits:
            active = bits & ((1 << per_page) - 1)
            block = table + index // per_page
            if active and any((pos := root.sector(8 * block + i)) and pos[0] for i in range(8)):
                data = root.block(block)
                for i in range(per_page):
                    ino = g * root.ipg + index + i + 1
                    if first <= ino <= count and active & (1 << i):
                        gen = integer(data, i * root.isize + 100)
                        size, extents = root.inode(ino, gen)
                        if size and extents:
                            yield [ino, gen, size, extents]
            bits >>= per_page
            index += per_page


def footprint(session, known):
    """Observe names and open/mapped files of the owned service without holding a lease."""
    files = {}
    missed = 0

    def record(path, how):
        nonlocal missed
        try:
            st = path.stat() if how == "fds" else path.lstat()
        except FileNotFoundError:  # Concurrent background unlink or descriptor close.
            missed += 1
            return
        key = st.st_dev, st.st_ino
        if key in known:
            info = files.setdefault(key, dict(identity=key, allocated=st.st_blocks * 512,
                                              links=st.st_nlink, names=0, fds=0, maps=0))
            info[how] += 1

    for base, _, names in os.walk(session.output):
        for name in names:
            record(Path(base) / name, "names")
    binding = session.binding
    pids = {int(p) for path in binding.cgroup.rglob("cgroup.procs") for p in path.read_text().split()}
    for pid in pids:
        proc = binding.proc_root / str(pid)
        try:
            check(binding.owned(pid), "unexpected process at barrier")
            for fd in (proc / "fd").iterdir():
                record(fd, "fds")
            for line in (proc / "maps").read_text().splitlines():
                r = mapping_line(line)
                if r and (key := (r["device"], r["inode"])) in known:
                    files.setdefault(key, dict(identity=key, allocated=None, links=None,
                                               names=0, fds=0, maps=0))["maps"] += 1
        except (FileNotFoundError, ProcessLookupError):
            missed += 1
    return dict(files=list(files.values()), missed=missed)


class LayoutTrace(SourceTrace):
    """Second-stage C diagnosis. No guest module or additional VM commands."""

    def __init__(self, out):
        super().__init__(out)
        self.known = set()

    def readers(self, engine, paths, saves):
        """Sample active successor pairs after migration, before any owner exits."""
        if "version_mode" not in engine.backend.session.target:
            return
        active = [p for p in paths if p.name in saves or not saves]
        if len(active) != 2:
            return
        labels = [p.name if p.name in saves else p.parent for p in active]
        if not all(labels):
            return
        captures = [engine.saves[k]["dax"]["capture"] for k in labels]
        if not any(c["compaction"] for c in captures):
            return
        rows = shared_observation(active, dict(sources=[s for c in captures for s in c["sources"]]))
        raw = canonical(dict(roots=labels, readers=[p.name for p in active], pages=rows))
        name = active[0].name + ".readers"
        (self.out / name).write_bytes(raw)
        engine.saves[labels[0]].setdefault("reader_samples", {})[name] = sha256(raw).hexdigest()

    def before(self, engine, saves):
        super().before(engine, saves)
        for name, saved in self.wave["saved"].items():
            directory = engine.bundle(name)
            save = engine.saves[name]
            for table in ("sources", "nodes"):
                self.known.update(tuple(s["identity"]) for s in saved[table][1:] if s)
            saved["ram"] = []
            for layer in save["ram_layers"]:
                filename = layer["digest"].replace(":", "_") + ".overlaybd.commit"
                st = (directory.parents[2] / "managed-layers" / filename).lstat()
                check(st.st_size == layer["size"], "changed RAM layer")
                self.known.add((st.st_dev, st.st_ino))
                saved["ram"].append([st.st_dev, st.st_ino])
            with closing(SourceRoot(directory, save["dax"]["capture"]["bindings"])) as root:
                layout = allocation(root)
                check(layout["blocks"] * PAGE <= saved["image_bytes"], "filesystem exceeds image")
                layout["files"] = list(changed_inodes(root, layout["blocks"]))
            raw = canonical(layout)
            (self.out / (name + ".ext4")).write_bytes(raw)
            saved["ext4_sha256"] = sha256(raw).hexdigest()
        self.wave["usage_before"] = footprint(engine.backend.session, self.known)
        self.wave["before_ns"] = engine.now()

    def after(self, engine):
        self.wave["usage_after"] = footprint(engine.backend.session, self.known)
        super().after(engine)
