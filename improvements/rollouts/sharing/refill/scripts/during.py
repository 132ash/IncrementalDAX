"""Observe siblings during work even if the first finisher later drops its cache."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace

from evaluation.checkpoint.lifecycle import shared_observation
from evaluation.checkpoint.writers import frontier_sample
from evaluation.workloads.runner.events import check
from . import pages
from .probe import Probe


def sweep(engine, caps, paths, capture, event):
    # Separate files and metadata from the observation at the normal barrier.
    shots = [SimpleNamespace(path=engine.out / f"{name}-{event}.events", meta={},
                             head=cap.head, ring=cap.ring) for name, cap in caps]
    frontier_sample(engine, shots)
    sources = shared_observation(paths, capture) if capture["guest_root"]["incremental_dax"] else []
    for i, ((_, cap), shot) in enumerate(zip(caps, shots)):
        shot.meta["sample"]["end"] = cap.head()
        frames = [[*row[:3], row[3+i]] for row in sources if row[3+i]]
        cap.meta.setdefault("during", []).append(dict(event=event, frames=frames, **shot.meta["sample"]))


class During(Probe):
    """Skip a boundary if the previous observation is still running."""
    def __init__(self, *args):
        super().__init__(*args)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.job = None

    async def after(self, p, op, row, result):
        await super().after(p, op, row, result)
        if p.parent and row["kind"] == "TOOL" and len(self.active) == 2:
            if self.job:
                if not self.job.done():
                    return
                self.job.result()
            caps = sorted(self.active.items())
            paths = [self.paths[name] for name, _ in caps]
            capture = p.e.saves[p.parent]["dax"]["capture"]
            self.job = self.pool.submit(sweep, p.e, caps, paths, capture, row["event_id"])

    def frontier(self, engine, wave):
        if self.job:
            self.job.result()
        super().frontier(engine, wave)

    async def close(self):
        self.pool.shutdown()
        await super().close()


def through_sample(meta, data, shot):
    """Count demand only before the sweep. Cache changes invalidate through its end."""
    for cursor, row in enumerate(pages.records(meta, data, shot["end"]), meta["start"]):
        if cursor < shot["start"] or row[0] not in "RFD":
            yield row


def classify(left, right):
    """Compare the same version in this run and pair of siblings only."""
    keys = left.keys() & right.keys()
    equal = {k for k in keys if left[k][0] == right[k][0]}
    inherited = {k for k in keys if left[k][1] == right[k][1] == "inherited"}
    rebuilt = {k for k in keys if left[k][1] == right[k][1] == "tool_refill"}
    mixed = {k for k in keys if {left[k][1], right[k][1]} == {"inherited", "tool_refill"}}
    return dict(inherited_same=inherited & equal, inherited_distinct=inherited - equal,
                rebuilt_same=rebuilt & equal, rebuilt_distinct=rebuilt - equal,
                mixed_same=mixed & equal, mixed_distinct=mixed - equal)


def report(folder):
    # Reuse the full archive, sequence, branch, event, run and metadata checks.
    summary = pages.report(folder)
    result = json.loads((folder / "result.json").read_bytes())
    evidence = json.loads((folder / "refill.json").read_bytes())
    save, = [e for e in result["events"] if e["kind"] == "SNAPSHOT"]
    bindings = save["dax"]["capture"]["bindings"]

    def load(name):
        return json.loads((folder / (name + ".json")).read_bytes()), (folder / (name + ".events")).read_bytes()

    root, raw = load(evidence["parent"])
    live, cache, _ = pages.parent(pages.records(root, raw, root["cut"]), *pages.index(evidence["files"], bindings))
    sources = {source: key for key, source in live.items()}
    children = {name: load(name) for name in evidence["children"]}
    triggers = {}
    for name, (meta, _) in children.items():
        for op in meta["ops"]:
            if op["kind"] == "TOOL":
                triggers[op["event_id"]] = name, op
    groups = [meta["during"] for meta, _ in children.values()]
    seen, previous, totals, timeline = set(), {}, {}, []
    for pair in zip(*groups, strict=True):
        event = pair[0]["event"]
        owner, op = triggers[event]
        check(event not in seen, "duplicate trigger")
        seen.add(event)
        pair_frames = []
        for (name, (meta, data)), shot in zip(children.items(), pair):
            check(shot["event"] == event and len(shot["rounds"]) == 2
                  and previous.get(name, meta["start"]) <= shot["start"] <= shot["end"] <= meta["sample"]["start"]
                  and (owner != name or op["end"] <= shot["start"]), "invalid sweep window")
            previous[name] = shot["end"]
            state = pages.child(through_sample(meta, data, shot), live, cache, bindings)
            frames = pages.read_frames(folder, f"{name}-{event}", shot, state)
            active = {k: (v, state["at_sample"][k][1]) for k, v in frames.items()}
            # Require successful D1 on M. Drop fault targets without a copy.
            for dev, ino, pos, frame in shot["frames"]:
                k = sources.get((dev, ino, pos))
                if k in state["tool_copy"] and k not in state["modified"]:
                    check(k not in active, "ambiguous source of demand")
                    active[k] = frame, "tool_refill"
            pair_frames.append(active)
        owners = {}
        for active in pair_frames:
            for key, (pfn, _) in active.items():
                check(pfn > 0 and owners.setdefault(pfn, key) == key, "ambiguous host frame")
        fields = classify(*pair_frames)
        for key, values in fields.items():
            totals.setdefault(key, set()).update(values)
        timeline.append(dict(branch=owner, tool=1 + op["index"], **{k: len(v) for k, v in fields.items()}))
    check(seen, "no observations")
    return dict(arm=summary["arm"], result_sha256=summary["result_sha256"], tools=len(triggers),
                sweeps=len(seen), union={k: len(v) for k, v in totals.items()},
                inherited_then_same=len(totals["inherited_same"] & totals["rebuilt_same"]),
                inherited_then_distinct=len(totals["inherited_same"] & totals["rebuilt_distinct"]),
                timeline=timeline)


if __name__ == "__main__":
    import sys
    print(json.dumps(report(Path(sys.argv[1])), indent=2))
