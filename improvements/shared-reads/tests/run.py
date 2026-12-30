"""Run the same small fork on the original and shared-read IDAX guests."""
import asyncio
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sys
import traceback

from evaluation.checkpoint.files.run import diagnostic_module
from evaluation.checkpoint.lifecycle import shared_observation
from evaluation.checkpoint.probes.sources import PAGE, SourceRoot
from evaluation.checkpoint.rollout.streams import Streams
from evaluation.checkpoint.run import python
from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.audit import check_policy, readbacks, retire
from evaluation.workloads.runner.backends import CLEAR_BUILD, SHARED_READ_BUILDS
from evaluation.workloads.runner.engine import Engine, graph_id
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.ram_verify import verify_run
from evaluation.workloads.runner.runtime import load_asb_runtime

GUEST = Path(__file__).with_name("guest.py").read_text()
SWITCHES = {"handoff_mode": "3", "discard_handoff": "Y"}


class Observe(Streams):
    program = GUEST

    async def action(self, p, expr):
        cap = self.active[p.name]
        start = cap.head()
        value = json.loads(await python(p, self.program + f"\nprint(json.dumps({expr}))"))
        cap.meta["ops"].append(dict(action=expr, start=start, end=cap.head(), result=value))
        return value

    async def start(self, p):
        await super().start(p)
        if p.parent:
            await self.action(p, "read_files()")
        else:
            self.files = await self.action(p, "prepare()")


class Fork(Engine):
    async def close_wave(self, paths, saves=(), release=()):
        if release:
            capture = self.saves["seed"]["dax"]["capture"]
            # Collect after both reads, before either child writes to a source.
            matched = set()
            for dev, ino, offset, a, b in shared_observation(paths, capture):
                if a and b:
                    check(a == b, "one immutable offset has two resident PFNs")
                    matched.add((dev, ino, offset))
            with closing(SourceRoot(self.bundle("seed"), capture["bindings"])) as root:
                pages = {}
                for name, (ino, gen, size) in self.probe.files.items():
                    rows = []
                    for page in range(size // PAGE):
                        src = root.resolve((ino, gen, page))
                        if name == "cold-hole" and not page:
                            check(src is None, "hole filled in parent")
                            continue
                        check(src is not None, f"unresolved source {name}/{page}")
                        rows.append([page, *src[:3], src[:3] in matched])
                    pages[name] = rows
            (self.out / "sources.json").write_bytes(canonical(pages))
            writer, reader = paths
            check((writer.name, reader.name) == ("left", "right"), "branch identity")
            await self.probe.action(writer, "modify()")
            await self.probe.action(writer, "verify(True)")
            await self.probe.action(reader, "verify(False)")
        await super().close_wave(paths, saves, release)

    async def playback(self):
        try:
            await super().playback()
        except BaseException:
            (self.out / "error.txt").write_text(traceback.format_exc())
            raise


async def run(root, label, *, observer=Observe, engine=Fork):
    work, target, case = await ready(root / "target.json", "django", "C", replay=True)
    check(target["optimization_build"] in (CLEAR_BUILD, *SHARED_READ_BUILDS)
          and target["replay_vcpus"] == 1 and target["replay_guest_mib"] == 4096,
          "wrong guest profile")
    check(label.isalnum(), "use a fresh alphanumeric label")
    out = root / "reads" / label
    out.mkdir(mode=0o700, parents=True)
    module = diagnostic_module(target)
    probe = observer("django", "C", module)
    graph = dict(schema=1, task="django", strategy="file-io", input=workload("django"),
                 capacity=2, guest=sha256(probe.program.encode()).hexdigest(),
                 module=probe.module_digest, waves=[
                     dict(paths=[dict(id="seed", parent=None, save="seed", ops=[])], release=[]),
                     dict(paths=[dict(id=x, parent="seed", save=None, ops=[])
                                 for x in ("left", "right")], release=["seed"])])
    graph["digest"] = graph_id(graph)
    (out / "graph.json").write_bytes(canonical(graph))

    def factory(backend, _):
        return engine(backend, out, graph, probe=probe, switches=SWITCHES)

    result = await load_asb_runtime().run_case(case, work, dict(mode="campaign"), target, out,
                                               engine_factory=factory, memory_cap_gib=12)
    result["variant"] = "C"
    (out / "receipt.json").write_bytes(canonical(result))
    print(result["status"], result.get("error"), result.get("service_cleanup"), flush=True)
    check(result["status"] == "PASS" and result["service_cleanup"]["verified"], "guest run failed")
    check_policy(result, "C")
    readbacks(result)
    check(result["effective"]["durable_flush"] is True and not result["effective"]["ksm"], "flush or KSM")
    verify_run(root, out, result)
    retire(root, result)
    (out / "verified.json").write_bytes(canonical(dict(build=target["build_id"],
        kernel=target["optimization_build"], receipt=sha256(canonical(result)).hexdigest())))


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1]).resolve(), sys.argv[2]))
