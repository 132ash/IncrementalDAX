"""Observe frozen rollouts at existing command boundaries, outside cost runs."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event
import zlib

from evaluation.checkpoint.lifecycle import resident
from evaluation.checkpoint.probes.stream import PAGE, RECORD, read_at
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, CLEAR_BUILD
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.run import approved_rollout, read_graph
from evaluation.workloads.runner.vm.target import resolve_target
from evaluation.setup.experiment.readiness import CPUS, RUN, seed_info, settle
from evaluation.checkpoint.rollout.replay import replay
from evaluation.checkpoint.rollout.streams import Streams
from evaluation.checkpoint.rollout.readers import clear_window, steady_progress
from evaluation.workloads.common.replay.receipts import shared_seed
from evaluation.checkpoint.rollout.versions import Published, lineage

ARMS = {"S": ("S", {}), "D": ("S", {"clear_cache": "Y"}),
        "I": ("C", {"handoff_mode": "3", "discard_handoff": "Y"})}
PROGRESS_CHANGED = "progress_changed"


def save(directory, name, data):
    with (directory / name).open("xb") as out:
        out.write(data)
    return sha256(data).hexdigest()


def sweep(engine, group, event, stop):
    """Bracket RAM with three source rounds. No waits on a working VM."""
    if stop.is_set():
        return None
    start_ns = engine.now()
    if not all(steady_progress(cap.meta["ops"], n, start_ns, start_ns)
               for cap, _, n in group.values()):
        return PROGRESS_CHANGED
    try:
        paths = {}
        for name, (cap, path, progress) in group.items():
            capture = engine.saves[path.parent]["dax"]["capture"]
            sources = {tuple(s["identity"]) for s in capture["sources"] if s["slot"]}
            paths[name] = dict(start=cap.head(), progress=progress, rounds=[],
                               sources=sources if capture["guest_root"]["incremental_dax"] else set())
        stable = {}
        for turn in range(3):
            for name, (cap, path, _) in group.items():
                if stop.is_set():
                    return None
                shot = paths[name]
                if shot["sources"]:
                    seen = resident(path, shot["sources"])
                    if turn:
                        seen = {k: frame for k, frame in seen.items() if stable[name].get(k) == frame}
                    stable[name] = seen
                if turn < 2:
                    # Save private pagemap entries, never read VM data frames.
                    data = b"".join(read_at(cap.ring.pm.fileno(), r["base_host_virt_addr"] // PAGE * 8,
                                            r["size"] // PAGE * 8) for r in cap.ring.spans)
                    shot["rounds"].append(data)
        for name, (cap, _, _) in group.items():
            paths[name]["end"] = cap.head()
            paths[name]["mapped"] = bool(paths[name].pop("sources"))
    except (OSError, ValueError) as exc:
        if stop.is_set() or str(exc) == "source VMA changed":
            return None
        raise
    if stop.is_set():
        return None
    # A queued job may start late, or one of the other VMs may have
    # completed a command between rounds. Never relabel a trigger.
    end_ns = engine.now()
    if not all(steady_progress(cap.meta["ops"], n, start_ns, end_ns)
               for cap, _, n in group.values()):
        return PROGRESS_CHANGED
    # Compression cannot lengthen the observation window or postpone retirement.
    for name, shot in paths.items():
        shot["window_ns"] = [start_ns, end_ns]
        stem = f"{name}-{event}"
        shot["rounds"] = [save(engine.out, f"{stem}.pm{i}.z", zlib.compress(data, 1))
                          for i, data in enumerate(shot["rounds"])]
        if name in stable:
            rows = [[*key, frame] for key, frame in stable[name].items()]
            shot["source_sha256"] = save(engine.out, stem + ".sources.z", zlib.compress(canonical(rows), 1))
    return paths


class ReaderProbe(Streams):
    """Never block a reader. Optionally keep just the latest pending trigger."""
    latest = False

    def __init__(self, *args):
        super().__init__(*args)
        self.files = ExitStack()
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.engine = None
        self.roots, self.jobs, self.stop = {}, {}, Event()
        self.progress, self.ancestors = {}, {}
        self.superseded = 0

    async def start(self, p):
        if not self.active:
            self.stop = Event()
        self.engine = p.e
        self.progress[p.name] = 0
        self.ancestors[p.name] = (self.ancestors[p.parent] | {p.parent}) if p.parent else set()
        await super().start(p)
        if p.parent:
            marker = self.frozen[p.parent][1]
            self.active[p.name].meta["inherited_marker"] = sha256(marker).hexdigest()

    def finish_stream(self, p, missed, files):
        cap = self.active[p.name]
        super().finish_stream(p, missed, files)
        if p.name not in self.frozen or not p.e.switches.get("clear_cache"):
            return
        # A guest can evict more than an entire ring between Z and RAM
        # capture. The parent has already archived that interval. Resume
        # the child *only* at the inherited, kretprobe-confirmed close.
        cursor, _, pages = self.frozen[p.name]
        with cap.path.open("rb") as src:
            src.seek((cursor - cap.meta["start"]) * RECORD.size)
            tail = src.read()
        window = clear_window(dict(cut=cursor, start=cursor), tail, True)
        self.frozen[p.name] = cursor + len(window) // RECORD.size, window[-RECORD.size:], pages

    async def after(self, p, op, row, result):
        await super().after(p, op, row, result)
        self.active[p.name].meta["ops"][-1]["feedback_ns"] = p.e.now()
        self.progress[p.name] += 1
        if not p.parent or self.stop.is_set():
            return
        group = {n: (cap, self.paths[n], self.progress[n]) for n, cap in self.active.items()
                 if any(n != other and self.ancestors[n] & self.ancestors[other] for other in self.active)}
        if p.name in group:
            self.submit(p.e, group, row["event_id"])

    def submit(self, engine, group, event):
        if self.jobs:
            previous = next(reversed(self.jobs))
            job = self.jobs[previous]
            if not self.latest and not job.done():
                return
            # cancel() cannot interrupt a running sweep. The single worker
            # owns at most one running and one queued observation.
            if self.latest and job.cancel():
                del self.jobs[previous]
                self.superseded += 1
        self.jobs[event] = self.pool.submit(sweep, engine, group, event, self.stop)

    def frontier(self, engine, wave):
        self.stop.set()

    def after_exit(self, names):
        engine = self.engine
        for name in names:
            if name in engine.saves:
                capture = engine.saves[name]["dax"]["capture"]
                # Retain read-only descriptors without delaying VM or snapshot
                # release. Do not inspect payloads while any reader can run.
                root = Published(engine.bundle(name), capture["bindings"])
                self.roots[name] = self.files.enter_context(closing(root))
        if len(self.paths) != sum(len(w["paths"]) for w in engine.graph["waves"]):
            return
        metadata = {k: sha256((engine.out / (k + ".json")).read_bytes()).hexdigest() for k in self.paths}
        layouts = {}
        for name, root in self.roots.items():
            meta = json.loads((engine.out / (name + ".json")).read_bytes())
            previous = lineage(layouts.get(meta["parent"]))
            layouts[name] = root.versions((engine.out / (name + ".events")).read_bytes(), meta, previous)
        evidence = dict(run_id=engine.run_id, graph=engine.graph["digest"], metadata=metadata, progress_version=2,
                        layouts=layouts, shots={event: job.result() for event, job in self.jobs.items()})
        if self.latest:
            evidence.update(trigger_policy="latest-pending-v1", superseded=self.superseded)
        digest = save(engine.out, "observations.json", canonical(evidence))
        # Anchor the stream and sample digests even on a forest with no cuts.
        engine.rows[0]["observations_sha256"] = digest

    async def close(self):
        self.stop.set()
        self.pool.shutdown()
        self.files.close()
        await super().close()


class LatestReaderProbe(ReaderProbe):
    latest = True


async def diagnose(seed, batch, label, graph, *, latest=False, observer=None):
    check(all(p.is_absolute() for p in (seed, batch, graph)) and graph.is_file()
          and not batch.exists(), "expected graph and fresh absolute batch paths")
    inventory = approved_rollout(graph, read_graph(graph))
    base = graph.parent.parent
    check(graph in inventory and seed == base / "seed" and not seed.is_relative_to(RUN.parents[1])
          and batch.parent == base, "expected a private diagnostic batch and audited graph")
    paths = {p.stem: p for p in inventory}
    build, _ = seed_info(base, dict.fromkeys(paths, 12), expected_build=CLEAR_BUILD, graph_paths=paths)
    shared_seed(base)
    check(os.sched_getaffinity(0) == set(map(int, CPUS.split(","))), "unexpected CPU affinity")
    arm, flags = ARMS[label]
    target = json.loads((seed / "target.json").read_bytes())
    target = resolve_target(BRANCH_VARIANTS[arm], target)
    check(target["build_id"] == build, "diagnostic installation changed")
    preflight = dict(build=target["build_id"], cpus=CPUS, node=0, order=[[graph.stem, label]],
                     samples=settle(seed, 20))
    try:
        probe = observer or (LatestReaderProbe if latest else ReaderProbe)
        await replay(seed, batch, arm, graph, probe, flags)
    finally:
        if batch.exists():
            save(batch, "ready.json", canonical(preflight))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("batch", type=Path)
    parser.add_argument("label", choices=ARMS)
    parser.add_argument("graph", type=Path)
    parser.add_argument("--latest", action="store_true", help="retain one pending tool-boundary observation")
    asyncio.run(diagnose(**vars(parser.parse_args())))
