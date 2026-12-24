"""Single-host diagnostics using the locked VM service and real snapshot handles."""

import asyncio
import json
import re
import sys
import traceback
from hashlib import sha256
from pathlib import Path

from evaluation.checkpoint.lifecycle import shared_observation
from evaluation.checkpoint.ownership import FileEvents
from evaluation.checkpoint.probes.stream import ROWS
from evaluation.checkpoint.run import python
from evaluation.setup.next_build import BUILD
from evaluation.workloads.runner.backends import HOST_BUILD, STANDARD_BUILDS
from evaluation.workloads.runner.audit import check_policy, retire
from evaluation.workloads.runner.engine import Engine, graph_id
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.ram_verify import verify_run
from evaluation.workloads.runner.runtime import load_asb_runtime

from . import guest as g
from . import layout

MODULE = BUILD / "file_rq/file_rq.ko"
HERE = Path(__file__).parent


def diagnostic_module(target):
    """Keep the probe with its guest. Timed runs never load a module."""
    if target["optimization_build"] not in STANDARD_BUILDS:
        return MODULE
    path = Path(target["manifest_path"])
    manifest = json.loads(path.read_bytes())
    module = path.with_name("file_rq.ko")
    record = manifest["standard_kvm"]
    check(manifest["build_id"] == target["build_id"] and record["build"] == target["optimization_build"]
          and module.resolve() == module
          and sha256(module.read_bytes()).hexdigest() == record["file_rq_sha256"],
          "wrong standard KVM file probe")
    return module


def scenario(phase, arm, *, held=False):
    """Each branch starts from the indicated immutable cut."""
    from .timing import WRITES
    from .refault import ORDERS
    if phase.startswith("time-"):
        check(arm in ("A", "C") and phase[5:] in (*ORDERS, *WRITES), "unsupported timed case")
    else:
        check(arm == "C" or (phase == "small" and arm in ("M", "S")), "unsupported diagnostic arm")
    files, jobs = {}, {}
    waves = []

    def wave(items, saves=(), release=()):
        paths = []
        for label, parent, file, action in items:
            jobs[label] = (file, action)
            paths.append(dict(id=label, parent=parent, ops=[], save=label if label in saves else None))
        waves.append(dict(paths=paths, release=list(release)))

    def trial(label, file, op, pair=True):
        wave([(label, "base", file, op)], [label])
        wave([(label + side, label, file, "read") for side in ("LR" if pair else "L")], release=[label])

    wave([("base", None, None, "prepare")], ["base"])
    if phase.startswith("time-"):
        files["tiny"] = ("make", 4)
        wave([("writer", "base", "tiny", WRITES.get(phase[5:], "page"))], ["writer"])
        wave([(side, "writer", "tiny", "prepare") for side in ("left", "right")], release=["writer"])
    elif phase == "refault":
        files["tiny"] = ("make", 4)
        wave([("writer", "base", "tiny", "page")], ["writer"])
        for order in (*ORDERS, "held") if held else ORDERS:
            wave([(order + side, "writer", "tiny", "prepare") for side in "LR"])
        waves[-1]["release"].append("writer")
    elif phase == "gate":
        files["tiny"] = ("make", 4)
        wave([("writer", "base", "tiny", "page")], ["writer"])
        wave([("left", "writer", "tiny", "read"), ("right", "writer", "tiny", "read")], ["left"])
        wave(
            [
                ("grand", "left", "tiny", "read"),
                ("original", "base", "tiny", "read"),
                ("published", "writer", "tiny", "read"),
            ],
            release=["left", "writer", "base"],
        )
    elif phase == "main":
        files["dense"] = ("make", 512)
        wave([("writer", "base", "dense", "1m")], ["writer"])
        wave(
            [("left", "writer", "dense", "read"), ("right", "writer", "dense", "read")], release=["writer"]
        )
        wave([("original", "base", "dense", "read")], release=["base"])
    elif phase in ("cap2", "cap8", "cap32"):
        files["data"] = ("make", 128)
        wave([("child", "base", "data", "read")])
        if phase == "cap32":
            wave([("batch" + str(i), "base", "data", "read") for i in range(8)])
    elif phase == "coverage":
        files["data"] = ("make", 512)
        for name in ("compact", "dispersed", "dense", "spread", "scan"):
            wave([(name, "base", "data", "read")])
    elif phase == "requests":
        files.update(dense=("make", 512), new=("new", 256), zeros=("zero", 512))
        for key, file, op in (
            ("small4", "dense", "4k"),
            ("medium", "dense", "256k"),
            ("shift", "dense", "shift"),
            ("new", "new", "new"),
            ("rewrite", "dense", "second"),
            ("zeros", "zeros", "1m"),
            ("random", "dense", "random"),
            ("warmY", "dense", "1m"),
            ("warmN", "dense", "1m"),
        ):
            trial(key, file, op)
    elif phase == "holes":
        files.update(hole=("hole", 16), dense=("make", 16))
        trial("map_hole", "hole", "mmap", False)
        trial("map_data", "dense", "mmap", False)
        trial("write_hole", "hole", "fill", False)
    elif phase == "small":
        for size in (64, 4, 512) if arm == "C" else (64,):
            file = "f" + str(size)
            files[file] = ("make", size)
            for op in ("partial", "page", "open") if arm == "C" else ("page",):
                trial(op + str(size), file, op, size == 64 and op == "page")
    elif phase == "ranges":
        files["f64"] = ("make", 64)
        for label in ("dirty", "sync", "warmdirty", "warmsync", "edgesdirty", "edgessync"):
            wave([(label, "base", "f64", "edges" if label.startswith("edges") else "page")])
    else:
        raise ValueError(phase)
    if phase.startswith("cap"):
        jobs["base"] = ("data", "prepare")
    if phase not in ("gate", "main"):
        waves[-1]["release"].append("base")
    return files, jobs, waves


class Diagnostic(FileEvents):
    def __init__(self, binary, phase, jobs, files, refs, buf, second, *, module=MODULE):
        super().__init__("django", "C", False, module=module, rows=2 * ROWS)
        self.binary, self.phase, self.jobs = binary, phase, jobs
        self.files, self.refs, self.buf, self.second = files, refs, buf, second
        self.info, self.identity, self.versions = {}, {}, {"base": "base"}

    async def call(self, p, action, expected=None, dirty=False):
        file, _ = self.jobs[p.name]
        size = self.files[file][1]
        cap = self.active[p.name]
        start = cap.head()
        ts = p.e.now()
        op = {"left": "page", "second": "1m"}.get(action, action)
        rec = await g.invoke(
            p,
            op,
            g.FILE + file,
            size,
            g.RAM + ("2" if action in ("left", "second") else ""),
            *(["dirty"] if dirty else []),
        )
        end = p.e.now()
        row = dict(action=action, start=start, stop=cap.head(), begin_ns=ts, end_ns=end, **rec)
        self.info[p.name]["ops"].append(row)
        check(rec["mode"] == 0o640 and rec["size"] == size * g.M, "wrong file size or mode")
        if file in self.identity:
            check(self.identity[file]["ino"] == rec["ino"], "file was replaced")
        if expected:
            key = "probe" if action == "probe" else "hashes"
            check(rec[key] == self.refs[file, expected][key], f"{p.name} {action}: wrong {expected} bytes")

    async def tag(self, p, value):
        self.versions[p.name] = value
        await python(p, f"open('/dev/shm/file-version','w').write({value!r})")

    async def start(self, p):
        file, action = self.jobs[p.name]
        rec = self.info[p.name] = dict(file=file, ops=[])
        if not p.parent and (self.phase.startswith("cap") or self.phase == "coverage"):
            await p.b.command("upload", p.sid, self.binary, g.TOOL)
            await python(
                p,
                f"""import os
os.chmod({g.TOOL!r},0o755)
open('/dev/shm/file-version','x').write('base')""",
            )
            self.identity = await g.metadata(p, ["data"])
        elif not p.parent:
            self.identity = await g.prepare(p, self.binary, self.files, self.buf, self.second)
        await self.start_stream(p)
        version = self.versions[p.parent or "base"]
        if p.name == "warmN":
            await python(p, "open('/sys/module/native_cache/parameters/full_overwrite','w').write('N')")
        rec["overwrite"] = "N" if p.name.startswith("warmN") else "Y"
        rec["before"] = await g.state(p, version, rec["overwrite"])
        if self.phase == "coverage":
            check(rec["before"]["disk"] == 32 << 30, "wrong working disk")
            if p.parent:
                pages = layout.placement(self.info["base"]["sources"]["data"])[p.name]
                await self.mapping(p, pages, rec)
            return
        if self.phase.startswith("cap"):
            check(rec["before"]["disk"] == int(self.phase[3:]) << 30, "wrong device capacity")
            await self.call(p, "read", "base")
            rec["read"] = await g.state(p, "base")
            return
        if action == "prepare":
            return
        if action == "read":
            await self.call(p, "read", version)
        else:
            await self.tag(p, action)
            if p.name.startswith("warm"):
                await self.call(p, "read", "base")
            if action == "second":
                await self.call(p, "1m")
            await self.call(p, action, dirty=p.name.endswith("dirty"))
            if action == "new":
                self.identity.update(await g.metadata(p, [file]))
            if self.phase == "ranges":
                await self.call(p, "probe", action)

    async def mapping(self, p, pages, rec):
        spans = []
        for i in pages:
            if spans and spans[-1][1] == i:
                spans[-1][1] += 1
            else:
                spans.append([i, i + 1])
        cap = self.active[p.name]
        start = cap.head()
        data = await python(
            p,
            f"""import os, mmap, hashlib, json, fcntl, struct
fd = os.open({g.FILE + "data"!r}, os.O_RDONLY)
ctl = os.open('/dev/idax-control', os.O_RDONLY)
def stats():
    return struct.unpack('6Q',fcntl.ioctl(ctl,0x80304928,bytes(48)))
h = hashlib.sha256()
with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as view:
    before = stats()
    for lo, hi in {spans!r}:
        for i in range(lo, hi):
            h.update(view[i*4096:(i+1)*4096])
    print(json.dumps(dict(before=before, live=stats(), digest=h.hexdigest())))""",
        )
        rec["mapping"] = dict(json.loads(data), start=start, stop=cap.head(), spans=spans)

    async def retire(self, p):
        version = self.versions.get(p.name, self.versions[p.parent or "base"])
        self.info[p.name]["after"] = await g.state(p, version, self.info[p.name]["overwrite"])
        await super().retire(p)


class Chain(Engine):
    async def close_wave(self, paths, saves=(), release=()):
        d = self.probe
        if d.phase.startswith("time-") and len(paths) == 2:
            await d.pair(self, paths)
        elif d.phase == "refault" and len(paths) == 2:
            from .refault import read_pair
            await read_pair(self, paths)
        elif len(paths) == 2 and paths[0].parent == paths[1].parent:
            left, right = paths
            cut = left.parent
            cap = self.saves[cut]["dax"]["capture"]
            data = canonical(shared_observation(paths, cap))
            (self.out / (cut + ".shared")).write_bytes(data)
            d.info[cut]["shared"] = sha256(data).hexdigest()
            if d.phase == "small":
                await d.call(left, "partial")
                await d.call(left, "probe", "page_private")
                await d.call(right, "probe", "page")
            if d.phase == "main":
                await d.call(left, "partial")
                await d.call(left, "probe", "isolated")
                await d.call(right, "probe", "1m")
            if d.phase == "gate":
                await d.tag(left, "left")
                await d.call(left, "left")
                await d.call(left, "read", "left")
                await d.call(right, "read", "page")
        await super().close_wave(paths, saves, release)
        for label in saves:
            if getattr(d, "upstream", False):
                continue
            names = list(d.files) if label == "base" else [d.jobs[label][0]]
            layout.capture(self, label, names)
        if d.phase == "refault" and "writer" in self.handles:
            from .refault import wrong_generation
            if "writer" in saves:
                await wrong_generation(self)
            self.residency("writer", enable=True)
        (self.out / "actions.json").write_bytes(canonical(dict(info=d.info, files=d.identity)))

    async def playback(self):
        try:
            await super().playback()
        except BaseException:
            (self.out / "error.txt").write_text(traceback.format_exc())
            raise


async def run(root, phase, arm, label, selection=None):
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", label), "invalid label")
    held = phase == "ept-held"
    timed = phase.startswith("time-")
    ept = phase in ("ept", "ept-n", "ept-held")
    batch = "N" if phase == "ept-n" else "Y"
    if ept:
        phase = "refault"
    files, jobs, waves = scenario(phase, arm, held=held)
    if (phase.startswith("cap") or phase == "coverage") and selection is None:
        from .capacity import exercise

        gib = 32 if phase == "coverage" else int(phase[3:])
        return await exercise(
            root,
            label,
            gib,
            lambda args: run(root, phase, arm, label, args),
            512 if phase == "coverage" else 128,
        )
    binary = root / "fixture"
    work, target, case = selection or await ready(root / "target.json", "django", arm)
    check(target["optimization_build"] in ("opt19-next", HOST_BUILD, *STANDARD_BUILDS), "unexpected build")
    if target["optimization_build"] in STANDARD_BUILDS:
        check(arm == "C" and target["host_source"] == "off" and batch == "Y", "standard KVM requires C and demand batching")
    if arm == "A":
        check(timed and target["optimization_build"] == "opt19-next" and "host_source" not in target,
              "expected plain AgentENV")
    elif phase == "refault" or timed:
        check(target["optimization_build"] in (HOST_BUILD, *STANDARD_BUILDS), "use the explicit host source experiment")
        check(batch == "Y" or target["host_source"] == "off", "candidate requires disabled private calls")
    out = root / "files" / label
    out.mkdir(mode=0o700, parents=True)
    actions = {
        name: {op for f, op in jobs.values() if f == name and op not in ("read", "prepare")}
        for name in files
    }
    if phase == "gate":
        actions["tiny"].add("left")
    if phase == "main":
        actions["dense"].add("isolated")
    if phase == "small":
        actions["f64"].add("page_private")
    buf = max(4, max(size for _, size in files.values()) // 2)
    if phase == "holes":
        buf = 16
    second = phase in ("gate", "requests")
    refs = g.reference(binary, out, files, actions, buf, second)
    module = None if timed else diagnostic_module(target)
    graph = dict(
        schema=1,
        strategy="file-io",
        input=work,
        capacity=max(len(w["paths"]) for w in waves),
        waves=waves,
        jobs=jobs,
        phase=phase,
        files=files,
        hashes={f"{f}/{v}": r for (f, v), r in refs.items()},
        inputs={
            f.name: sha256(f.read_bytes()).hexdigest()
            for f in (
                binary,
                *((HERE / "timing.py",) if timed else (module,)),
                HERE / "fixture.c",
                HERE / "guest.py",
                HERE / "run.py",
                HERE / "layout.py",
                HERE / "capacity.py",
                *((HERE / "refault.py",) if phase == "refault" or timed else ()),
                *((HERE / "held.py",) if held else ()),
                *((HERE / "bounds.py",) if held and target.get("standard_prefault") not in (None, "hints") else ()),
            )
        },
    )
    switches = {} if timed else {"count_writes": "Y"}
    if ept:
        graph["inputs"]["ept.py"] = sha256((HERE / "ept.py").read_bytes()).hexdigest()
        graph["ept"] = True
        switches["demand_batch"] = graph["demand_batch"] = batch
    graph["digest"] = graph_id(graph)
    (out / "graph.json").write_bytes(canonical(graph))
    if timed:
        from .timing import Timing
        observer = Timing(binary, phase, jobs, files, refs, upstream=arm == "A")
    else:
        observer = Diagnostic(binary, phase, jobs, files, refs, buf, second, module=module)

    def factory(backend, _):
        return Chain(backend, out, graph, probe=observer, switches=switches)

    result = await load_asb_runtime().run_case(
        case, work, dict(mode="campaign"), target, out, engine_factory=factory, memory_cap_gib=30.5
    )
    print(phase, arm, result["status"], result.get("error"), result.get("service_cleanup"), flush=True)
    check(result["status"] == "PASS" and result["service_cleanup"]["verified"], "failed VM run")
    check_policy(result, arm)
    if arm == "A":
        check(result["backend"] == "agentenv-upstream" and not result["effective"]["ksm"]
              and result["effective"]["durable_flush"] == "unknown", "upstream baseline changed")
        retire(root, result)
        return
    check(result["effective"]["durable_flush"] is True and not result["effective"]["ksm"], "flush or KSM")
    verify_run(root, out, result)
    retire(root, result)
    if phase == "coverage":
        g.verify_mapping(binary, out, observer.info)


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1]).resolve(strict=True), *sys.argv[2:]))
