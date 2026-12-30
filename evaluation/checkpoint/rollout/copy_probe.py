"""Supplement the stock diagnostic stream for an independently registered cp replay."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import struct

from evaluation.checkpoint.probes import stream
from evaluation.checkpoint.rollout.diagnose import ARMS, LatestReaderProbe, diagnose, save, sweep
from evaluation.checkpoint.run import python
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.run import read_graph

DELAYS_MS = (200, 500, 850, 1300, 1900, 2700, 3700, 5000, 6500, 8500)
SOURCE = Path(__file__).resolve().parents[1] / "probes/copy_trace.c"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read_page(cap, page, length):
    addr = stream.translate(cap.ring.spans, page)
    return stream.read_at(cap.ring.mem.fileno(), addr, length)


def position(cap):
    magic, end = struct.unpack("<8sQ", read_page(cap, cap.copy_pages[0], 16))
    check(magic == b"CPTRACE1" and end <= stream.ROWS, "invalid or overflowing cp stream")
    return end


def during(engine, group, origin, stop):
    """Only the observer has a timer. Never wait on or delay any application."""
    samples = {}
    for ms in DELAYS_MS:
        if stop.wait(max(0, (origin + ms * 10**6 - engine.now()) / 1e9)):
            break
        if any("feedback_ns" in cap.meta["ops"][0] for cap, _, _ in group.values()):
            break
        try:
            heads = {n: position(cap) for n, (cap, _, _) in group.items()}
        except (OSError, ValueError):
            if stop.is_set():
                break
            raise
        key = f"cp{ms}"
        shot = sweep(engine, group, key, stop)
        if isinstance(shot, dict):
            for n, row in shot.items():
                row["cp_before"] = heads[n]
        samples[key] = shot
    return samples


class CopyProbe(LatestReaderProbe):
    def __init__(self, *args, module, registration):
        super().__init__(*args)
        self.extra, self.registration = module, registration
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.early = None
        self.prefix = {}
        self.group = tuple(registration["readers"])

    async def start(self, p):
        await super().start(p)
        cap = self.active[p.name]
        if not p.parent:
            check(digest(self.extra) == self.registration["module_sha256"], "changed cp module")
            name = "/opt/asb-input/copy_trace.ko"
            await p.b.command("upload", p.sid, self.extra, name)
            install = stream.INSTALL.replace("/opt/asb-input/probe.ko", name).replace("idax_observe", "idax_copy")
            missed, *pages = map(int, (await python(p, install)).split())
            check(not missed and len(set(pages)) == len(pages) == 1 + stream.ROWS * stream.RECORD.size // stream.PAGE
                  and all(stream.offset(i) < 4 * stream.GIB for i in pages), "bad cp stream allocation")
            self.copy_pages = pages
        cap.copy_pages = self.copy_pages
        check(not set(cap.ring.pages).intersection(cap.copy_pages), "aliased streams")
        start = position(cap)
        check(start == self.prefix.get(p.parent, (0, None))[0], "wrong inherited cp cursor")
        cap.meta["cp"] = dict(start=start, module_sha256=self.registration["module_sha256"])

    async def before(self, p, op, row):
        await super().before(p, op, row)
        cap = self.active[p.name]
        cap.meta["ops"][-1]["cp_start"] = position(cap)
        if (not self.early and p.name in self.group and
                all(n in self.active and self.active[n].meta["ops"] for n in self.group)):
            group = {n: (self.active[n], self.paths[n], 0) for n in self.group}
            self.early = self.worker.submit(during, p.e, group, p.e.now(), self.stop)

    async def after(self, p, op, row, result):
        cap = self.active[p.name]
        cap.meta["ops"][-1]["cp_end"] = position(cap)
        await super().after(p, op, row, result)

    async def retire(self, p):
        cap = self.active[p.name]
        missed = int(await python(p, "print(open('/proc/idax_copy').readline())"))
        start, end = cap.meta["cp"]["start"], position(cap)
        check(not missed and end == cap.meta["ops"][-1]["cp_end"], "unobserved cp events")
        size = end * stream.RECORD.size
        raw = b"".join(read_page(cap, cap.copy_pages[1 + off // stream.PAGE], min(size - off, stream.PAGE))
                       for off in range(0, size, stream.PAGE))
        if p.parent:
            check(sha256(raw[:start * stream.RECORD.size]).hexdigest() == self.prefix[p.parent][1],
                  "changed cp prefix")
        proof = save(p.e.out, p.name + ".cp", raw)
        self.prefix[p.name] = end, proof
        cap.meta["cp"].update(end=end, missed=missed, sha256=proof)
        await super().retire(p)

    def after_exit(self, names):
        super().after_exit(names)
        if self.early and "observations_sha256" in self.engine.rows[0]:
            evidence = dict(registration=self.registration, run_id=self.engine.run_id, shots=self.early.result())
            self.engine.rows[0]["copy_sha256"] = save(self.engine.out, "copy.json", canonical(evidence))

    async def close(self):
        self.stop.set()
        self.worker.shutdown()
        await super().close()


async def main(seed, batch, label, graph):
    registration = json.loads((seed.parent / "copy-registration.json").read_bytes())
    source = read_graph(graph)
    group = registration["readers"]
    module = seed.parent / "copy/copy_trace.ko"
    check(registration["graph"] == source["digest"] and registration["source_sha256"] == digest(SOURCE)
          and registration["module_sha256"] == digest(module) and registration["delays_ms"] == list(DELAYS_MS)
          and registration["order"] == list(ARMS) and registration["cost"] is False
          and len(set(group)) == len(group) >= 2
          and set(group) <= {p["id"] for p in source["waves"][-1]["paths"]
                             if p["parent"] and p["ops"][0]["kind"] == "TOOL"}, "wrong cp experiment")
    await diagnose(seed, batch, label, graph, observer=partial(CopyProbe, module=module, registration=registration))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("batch", type=Path)
    parser.add_argument("label", choices=ARMS)
    parser.add_argument("graph", type=Path)
    asyncio.run(main(**vars(parser.parse_args())))
