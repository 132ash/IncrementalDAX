"""Recorded, unmodified tool paths for the opt19-next application experiments."""
import argparse
import asyncio
import base64
from hashlib import sha256
import json
from pathlib import Path
import shutil

from evaluation.workloads.runner.engine import Engine, graph_id, validate
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.audit import check_policy, retire, check_version
from evaluation.workloads.runner.backends import HOST_BUILD, LATE_BUILD, VERSION_BUILD
from evaluation.workloads.runner.policy import CAPS, COMPACT, GRAPHS
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.runtime import load_asb_runtime
from . import ram

LABELS = {"django": "django-patr", "ruff": "ruff-bpo"}
PATHS = {"django": (("g0r2",), ("g1r2",), ("g2r0", "g2r1")),
         "ruff": (("trunk1",), ("trunk2",))}
ARMS = ("A", "M", "C", "W", "T", "B", "TB", "fault")
BACKGROUND = 96 * 2**20


def fragment(app, diagnostic=False):
    original = json.loads((GRAPHS / (LABELS[app] + ".json")).read_bytes())
    validate(original)
    waves, held = [], []
    for names, wave in zip(PATHS[app], original["waves"]):
        paths = [p for p in wave["paths"] if p["id"] in names]
        check(tuple(p["id"] for p in paths) == names, "missing or reordered path")
        held += [p["save"] for p in paths if p["save"]]
        waves.append(dict(paths=paths, release=[]))
    check(held == [g[0] for g in PATHS[app][:2]], "unexpected cuts")
    if diagnostic:
        # Post-application checks, excluded in their entirety from timed trials.
        parent = held[0] if app == "django" else held[1]
        waves.append(dict(paths=[dict(id="audit", parent=parent, ops=[], save=None)], release=[]))
    waves[-1]["release"] = held[::-1]
    graph = dict(schema=1, task=original["task"], strategy="opt19-next", input=original["input"],
                 capacity=max(map(len, PATHS[app])), source=original["digest"], waves=waves,
                 digests_only=True, diagnostic=diagnostic)
    graph["digest"] = graph_id(graph)
    check(validate(graph) == 2, "wrong depth")
    return graph


def check_fragments():
    for app in PATHS:
        for diagnostic in (False, True):
            print(app, "diagnostic" if diagnostic else "cost", fragment(app, diagnostic)["digest"])


async def python(p, code):
    result = await p.b.command("exec", p.sid, "--", "python3", "-IBS", "-c", code, timeout=90)
    check(result.get("exit_code", 0) == 0 and not result.get("stdout_truncated"),
          "diagnostic command failed or truncated " + result.get("stderr", "")[-260:])
    return result["stdout"].strip()


async def rows(p, count):
    output = bytearray()
    while len(output) < count * 128:
        text = await python(p, f'''import base64, os
fd=os.open('/proc/idax_discard', os.O_RDONLY)
print(base64.b64encode(os.pread(fd, 32768, {len(output)})).decode())''')
        chunk = base64.b64decode(text, validate=True)
        check(chunk and len(chunk) % 128 == 0, "truncated discard sample")
        output.extend(chunk)
    check(len(output) == count * 128, "discard sample count changed")
    return bytes(output)


def controls(app, arm, diagnostic):
    check(arm in ARMS and (arm != "fault" or diagnostic and app == "django")
          and (not diagnostic or arm not in ("A", "M", "C")), "invalid arm")
    if arm == "A":
        return {}
    return dict(handoff_mode="0" if arm in ("M", "C") else "2",
                discard_handoff="Y" if arm in ("T", "TB", "fault") else "N",
                discard_sample=str((1 if app == "django" else 128) if diagnostic else 0),
                discard_reuse="N", discard_timeout="Y" if arm == "fault" else "N")


# Diagnostics modify only a private post-verification branch, after its final tool.
FILES = ("django/db/migrations/operations/models.py", "tests/migrations/test_optimizer.py")
# Captured on the original W parent before either file was changed.
ORIGINAL = ["8e0bfa5648077a51d6f80ca554d3c6d7468028ddcbad147d391ac4d3b86c1302",
            "bffe3c1ea6de951bd2af2ef2dd68636e165bd29f4dc2af855f6697f33b69080b"]
VERSIONS = f'''import hashlib, json, os
os.chdir("/testbed")
def digest(name):
    with open(name,"rb") as f: return hashlib.sha256(f.read()).hexdigest()
print(json.dumps([digest(p) for p in {FILES!r}]))'''


async def check_children(p, pages):
    # Post-verification only. Use the discovered inode, not a fixed block
    # address or a digest search across all of guest memory.
    sectors = {str(x["ino"]): x["sector"] for x in pages
               if x["installed"] and x["index"] == 0 and x["sector"] is not None}
    return await check_versions(p, pages, sectors)


async def check_versions(p, pages, sectors):
    data = await python(p, f'''import hashlib, json, mmap, os, glob, fcntl, struct
os.chdir("/testbed")
sectors={sectors!r}
root=os.open("/dev/vdb", os.O_RDONLY | os.O_DIRECT)
buf=mmap.mmap(-1,4096)
rows=[]
for name in list({FILES!r})+sorted(glob.glob("tests/migrations/__pycache__/test_optimizer.*.pyc")):
    with open(name,"rb") as f:
        ino=os.fstat(f.fileno()).st_ino
        if str(ino) not in sectors: continue
        gen=struct.unpack("I",fcntl.ioctl(f,0x80087601,bytes(8))[:4])[0]
        assert os.preadv(root,[buf],sectors[str(ino)]*512)==4096
        rows.append([ino,gen,hashlib.sha256(f.read(4096)).hexdigest(),hashlib.sha256(buf).hexdigest()])
print(json.dumps(rows))''')
    found = json.loads(data)
    for ino, gen, file_hash, block_hash in found:
        matches = [x for x in pages if (x["ino"], x["igen"], x["index"]) == (ino, gen, 0)]
        check(len(matches) == 1 and matches[0]["source_match"]
              and file_hash == block_hash == matches[0]["original_sha256"],
              "file, root block and sealed version differ")
    return found


async def check_build_pages(p, samples):
    # Extra, post-graph audit of the final candidate. Include both early and
    # frozen writes. The two layers may contain different inode generations,
    # so only test the newest cut through the newest guest's live filesystem.
    pages = samples["pages"]
    chosen = []
    for state in ("before", "freeze", "both", "unknown"):
        eligible = [x for x in pages if x["installed"] and x["source_match"] and
                    x["sector_match"] and x["block_phase"] == state]
        chosen.extend(eligible[:16])
    targets = [[x[k] for k in ("ordinal", "ino", "igen", "logical", "sector")] for x in chosen]
    rows = json.loads(await python(p, f'''import hashlib, json, mmap, os, fcntl, struct, stat
targets={targets!r}
selected={{x[1] for x in targets}}
root=os.open("/dev/vdb",os.O_RDONLY|os.O_DIRECT)
buf=mmap.mmap(-1,4096)
out=[]
for base,dirs,files in os.walk("/testbed/target"):
    for name in files:
        path=os.path.join(base,name)
        s=os.stat(path,follow_symlinks=False)
        if not stat.S_ISREG(s.st_mode) or s.st_ino not in selected: continue
        with open(path,"rb",buffering=0) as f:
            gen=struct.unpack("I",fcntl.ioctl(f,0x80087601,bytes(8))[:4])[0]
            for n,ino,igen,off,sector in targets:
                if (ino,igen)!=(s.st_ino,gen): continue
                assert os.preadv(root,[buf],sector*512)==4096
                out.append([n,hashlib.sha256(os.pread(f.fileno(),4096,off)).hexdigest(),
                             hashlib.sha256(buf).hexdigest()])
        selected.remove(s.st_ino)
print(json.dumps(out))'''))
    hashes = {x["ordinal"]: x["original_sha256"] for x in chosen}
    for ordinal, file_hash, block_hash in rows:
        check(file_hash == block_hash == hashes.pop(ordinal), "restored build page mismatch")
    samples.update(checked_ordinals=[entry[0] for entry in rows], selected=len(chosen))


class Observe:
    def __init__(self, app, arm, diagnostic):
        self.flags = controls(app, arm, diagnostic)
        self.arm, self.app, self.diagnostic = arm, app, diagnostic
        self.exports, self.roots, self.io, self.samples, self.views = {}, {}, {}, {}, {}
        self.settings = {}

    async def start(self, p):
        if not p.parent:
            bg = BACKGROUND if self.arm in ("B", "TB") else None
            result = await python(p, f'''import json, pathlib
params=pathlib.Path("/sys/module/native_cache/parameters")
for name, value in {self.flags!r}.items():
    (params/name).write_text(value+"\\n")
    assert (params/name).read_text().strip()==value
vm=pathlib.Path("/proc/sys/vm")
value={bg!r}
if value is not None: (vm/"dirty_background_bytes").write_text(str(value)+"\\n")
print(json.dumps({{k:int((vm/k).read_text()) for k in ("dirty_background_bytes","dirty_background_ratio",
        "dirty_ratio","dirty_bytes","dirty_writeback_centisecs","dirty_expire_centisecs")}}))''')
            self.settings = json.loads(result)
            check(bg is None or self.settings["dirty_background_bytes"] == bg, "background limit")
        if not self.diagnostic:
            return
        from . import io_probe
        from .pages import discard_counts, inspect
        if not p.parent:
            if self.app == "ruff":
                await io_probe.load(p, blocks=True)
            else:
                await io_probe.load(p, module=getattr(self, 'io_module', io_probe.MODULE))
            return
        if p.name in ("g1r2", "g2r0", "trunk2") or p.name == "audit" and self.app == "ruff":
            parent = p.parent
            self.io[parent] = await io_probe.read(p)
            stat = discard_counts(await python(p, "print(open('/sys/module/native_cache/parameters/discard_counts').read())"))
            raw = await rows(p, stat["samples"])
            (p.e.out / (parent + ".bin")).write_bytes(raw)
            save = p.e.saves[parent]
            self.samples[parent] = dict(stats=stat, digest=sha256(raw).hexdigest(),
                pages=inspect(p.e.bundle(parent), save, self.exports[parent], raw, int(self.flags["discard_sample"])))
            if self.app == "ruff":
                self.samples[parent]["blocks"] = await io_probe.read_blocks(p, self.samples[parent]["pages"])
            if self.arm == "fault" and p.name == "g1r2":
                await python(p, '''from pathlib import Path
d=Path("/sys/module/native_cache/parameters")
(d/"discard_reuse").write_text("Y\\n")
(d/"discard_timeout").write_text("N\\n")''')
        if self.app == "django" and p.name == "audit":
            self.views[p.name] = json.loads(await python(p, VERSIONS))
        elif p.name == "audit":
            self.views[p.name] = await python(p, '''import subprocess
print(subprocess.check_output(["/testbed/target/debug/ruff","--version"], text=True))''')
            if self.arm == "TB":
                await check_build_pages(p, self.samples["trunk2"])

    async def before(self, p, op, row):
        pass

    async def after(self, p, op, row, result):
        pass

    async def retire(self, p):
        self.roots[p.vm] = p.b.root_io(p.sid)
        if self.diagnostic and p.name in p.e.saves:
            self.exports[p.name] = ram.capture(p.b.session.output / "service", p.sid)


class Trial(Engine):
    async def close_wave(self, paths, saves=(), release=()):
        if {p.name for p in paths} == {"g2r0", "g2r1"} and (self.probe.diagnostic or self.source_trace):
            if self.source_trace:
                await self.probe.siblings(paths)
            left, right = paths
            for p in paths:
                self.probe.views[p.name] = json.loads(await python(p, VERSIONS))
                pages = self.probe.samples["g1r2"]["pages"]
                if self.source_trace:
                    found = await check_versions(p, pages, {str(x["ino"]): x["sector"] for x in pages})
                    check(len(found) == len(pages), "missing restored version")
                else:
                    found = await check_children(p, pages)
                self.probe.views[p.name + "_pages"] = found
            check(self.probe.views["g2r0"] == self.probe.views["g2r1"], "different child versions")
            self.probe.views["local"] = json.loads(await python(left, '''
import os
fd=os.open("/testbed/tests/migrations/test_optimizer.py",os.O_RDWR)
before=os.pread(fd,4096,0)
assert len(before)==4096
assert os.pwrite(fd,b"!"*64,2016)==64
assert os.pread(fd,4096,0)==before[:2016]+b"!"*64+before[2080:]
os.close(fd)
''' + VERSIONS))
            after = json.loads(await python(right, VERSIONS))
            check(after == self.probe.views["g2r1"] != self.probe.views["local"], "private write leaked")
        await super().close_wave(paths, saves, release)

    async def run(self, work, plan):
        result = await super().run(work, plan)
        p = self.probe
        result.update(switches=p.flags, vm_writeback=p.settings,
                      treatment=p.arm, app=p.app, confirmation="same_host")
        for e in result["events"]:
            if e["kind"] == "RETIRE":
                e["root_end"] = p.roots[e["sandbox_id"]]
        if p.diagnostic or self.source_trace:
            if p.app == "django":
                check(p.views["audit"] == ORIGINAL != p.views["g2r0"], "old root changed")
            result.update(versions=p.views)
        if p.diagnostic:
            check(set(p.samples) == set(p.io) == set(self.saves), "missing frozen diagnostics")
            result.update(next_io=p.io, next_samples=p.samples)
        if hasattr(p, "late"):
            result["late"] = p.late
        return result


async def run(root, phase, app, arm):
    diagnostic = phase in ("diagnostic", "ownership", "lifecycle", "late")
    graph = fragment(app, diagnostic)
    build = json.loads((root / "target.json").read_bytes())["optimization_build"]
    check(build != HOST_BUILD or phase == "lifecycle", "host source experiment uses C lifecycle")
    version = build == VERSION_BUILD
    check((phase == "late") == (build == LATE_BUILD), "late binding needs its own installation")
    check(not version or phase == "lifecycle", "use lifecycle or replay for version experiments")
    if phase == "late":
        from .late import LateBinding
        check(app == "django", "one-slot diagnosis uses Django")
        observe = LateBinding(arm)
    elif phase == "ownership":
        from .ownership import Ownership
        check(arm == "W", "ownership diagnostics require W")
        observe = Ownership(app)
    elif phase == "lifecycle":
        from .lifecycle import Lifecycle, FileTrace
        check(arm == "C", "file diagnostics require C")
        from evaluation.setup.version_build import BUILD
        observe = Lifecycle(app, probe_dir=BUILD / "probes" if version else None)
    else:
        observe = Observe(app, arm, diagnostic)
    variant = arm if arm in ("A", "M") else "C"
    for path in (root, Path.cwd()):
        check(shutil.disk_usage(path).free >= 20 * 2**30, "disk reserve")
    work, target, case = await ready(root / "target.json", app, variant, version_trace=version)
    check(target["optimization_build"] in ("opt19-next", VERSION_BUILD, LATE_BUILD, HOST_BUILD) and graph["input"] == work, "release or image")
    compact = arm not in ("A", "M", "C")
    if compact:
        target["capture_options"] = case["env"] = COMPACT
    out = root / phase / app / arm
    out.mkdir(mode=0o700, parents=True)
    (out / "graph.json").write_bytes(canonical(graph) + b"\n")

    def factory(backend, _):
        trace = FileTrace(out / "source-trace") if phase == "lifecycle" else None
        trial = Trial(backend, out, graph, wait="recorded", probe=observe, source_trace=trace)
        if app == "ruff" and not diagnostic:
            trial.terminal_branch = "trunk2"
        return trial

    result = await load_asb_runtime().run_case(
        case, work, dict(mode="campaign"), target, out, engine_factory=factory,
        memory_cap_gib=CAPS[LABELS[app]])
    print(out, result["status"], result.get("error"), result.get("elapsed_ns"), flush=True)
    if result["status"] != "PASS":
        print(str(result.get("failure_diagnostics"))[-2000:])
        raise SystemExit(1)
    verify_events(graph, result)
    if version:
        check_version(result, target["version_mode"], True, root)
    else:
        check_policy(result, "C-compact" if compact else variant)
    check(result["service_cleanup"]["verified"], "service cleanup failed")
    if variant != "A":
        from evaluation.workloads.runner.ram_verify import verify_run
        verify_run(root, out, result)
    retire(root, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("phase", choices=("diagnostic", "cost", "ownership", "lifecycle", "late"))
    parser.add_argument("app", choices=LABELS)
    parser.add_argument("arm")
    args = parser.parse_args()
    choices = ARMS
    if args.phase == "late":
        from .late import MODES
        choices = MODES
    if args.arm not in choices:
        parser.error("invalid arm for this phase")
    asyncio.run(run(args.root.resolve(), args.phase, args.app, args.arm))
