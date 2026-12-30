"""Original-wave siblings, including unsaved paths. Only aggregates leave the batch."""
import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from multiprocessing import get_context
from pathlib import Path

from evaluation.checkpoint.probes.branches import BranchCut
from evaluation.checkpoint.probes.records import ACTIONS, archive
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.archive.checkpoint import content_report as measure
from evaluation.archive.checkpoint.writer_report import scan

PAGE = measure.PAGE


class Roots:
    """Supply each child with its own history. Keep a separate sealed cross-check."""

    def __init__(self):
        self.history = {}
        self.sealed = {}

    def __call__(self, path, current, table, history, physical, layout):
        name = path["id"]
        self.history[name] = history.union(table.values())
        sealed = self.sealed[name] = {}

        def visit(f, file_id, pages, changed):
            for i, b in pages.items():
                if b in changed:
                    sealed[f, i] = (table[b], b, file_id)
        return visit


def good_file(cut, f):
    return (f not in cut.unknown and f not in cut.pending and f in cut.lengths
            and cut.written[f] == cut.success[f])


def completed(p):
    # With dioread_nolock the request can be complete while the extent still
    # reads as a hole. Require a matching conversion for this version.
    return (p.confirmed and p.verified_io and
            (not p.conversion or (p.mapping == p.sector and p.initialized > p.completed)))


def complete_file(pages, size):
    """Only reconstruct files observed end to end, including the valid tail."""
    count = (size + PAGE - 1) // PAGE
    if len(pages) != count:
        return None
    h = sha256(size.to_bytes(8, "little"))
    for i in range(count):
        p = pages.get(i)
        if not (p and p.links and p.digest and p.valid == min(PAGE, size - i * PAGE)
                and p.version < p.success):
            return None
        h.update(p.digest)
    return h.digest()


def verify_frozen(cut, sealed):
    checked = whole = 0
    ids = {}
    for (f, i), (digest, block, file_id) in sealed.items():
        p = cut.files.get(f, {}).get(i)
        if not (p and good_file(cut, f) and p.valid == PAGE and completed(p)
                and p.version < p.success and p.links):
            continue
        check(p.digest == digest and p.sector == block * 8, "guest vs sealed page or block mismatch")
        checked += 1
        if f not in ids:
            ids[f] = complete_file(cut.files[f], cut.lengths[f])
        if ids[f] is not None:
            check(ids[f] == file_id, "guest vs sealed file mismatch")
            whole += 1
    return dict(sealed_full=len(sealed), checked=checked, checked_file_pages=whole)


class Commands:
    """Bound guest events by host command intervals on the common engine clock."""

    def __init__(self, path, meta, events):
        windows = {e["event_id"]: e for e in events
                   if e["branch_id"] == path["id"] and e["kind"] in ACTIONS}
        self.ends = [op["end"] for op in meta["ops"]]
        self.intervals = [windows[op["event_id"]] for op in meta["ops"]]
        self.ops = path["ops"]

    def bounds(self, ready, read):
        # A writeback between commands is no later than the next command's
        # end. Do not interpolate times inside a command or across a WAIT.
        return (self.intervals[bisect_left(self.ends, ready)]["end_ns"],
                self.intervals[bisect_left(self.ends, read)]["start_ns"])


def producer(p):
    if not p.actor or p.mixed:
        return "unknown"
    _, _, comm, _, suffix = p.actor
    if comm == b"git" and suffix == b"dex.lock":
        return "git-dex.lock"
    if comm == b"rustc" and suffix == b"part.bin":
        return "rustc-part.bin"
    if comm.startswith(b"python"):
        return "python-source" if suffix.endswith(b".py") else "python-other"
    return {b"git": "git-other", b"ld": "ld", b"rustc": "rustc-other",
            b"cargo": "cargo"}.get(comm, "other")


class Sample:
    def __init__(self, commands):
        self.commands = commands
        self.stats = Counter()
        self.files = defaultdict(set)
        self.actors = {}
        self.producers = {}
        self.read = {}
        self.later = {}
        self.survived = set()
        self.locations = {}
        self.old = set()

    def add(self, p, fid, history, io):
        d = p.digest
        if d == measure.ZERO:
            self.stats["zero"] += 1
            return
        self.stats["W"] += 1
        if d in history:
            self.old.add(d)
        else:
            self.files[fid].add(d)
        actor = p.actor[:2] if p.actor and not p.mixed else ("other", None)
        if self.actors.setdefault(d, actor) != actor:
            self.actors[d] = ("other", None)
        if io:
            role = producer(p)
            if self.producers.setdefault(d, role) != role:
                self.producers[d] = "unknown"
        ready = max(p.success, p.completed, p.initialized) if io else p.success
        if p.read > ready:
            self.reader(self.read, d, ready, p.read)
        if io:
            check(p.sector not in self.locations, "aliased writeback")
            self.locations[p.sector] = d

    def reader(self, readings, d, ready, seq):
        by, after = self.commands.bounds(ready, seq)
        first, last = readings.get(d, (by, after))
        readings[d] = min(first, by), max(last, after)


class FollowingCut(BranchCut):
    """Keep readers of a qualifying version even if a verifier later replaces it."""

    follow = None

    def watched(self, f, p):
        # The original page must still have the same last write, not just
        # the same digest. Truncate and inode reuse already drop the page.
        return (p.version <= self.start_follow and f not in self.unknown and completed(p)
                and p.digest == self.follow.locations.get(p.sector) and p.digest is not None)

    def event(self, seq, row, app):
        super().event(seq, row, app)
        if not self.follow or not app or row[-1] not in (ord("R"), ord("F")):
            return
        off, size, ino, gen, extra, tag = row
        f = ino, gen
        if extra or f not in self.files:
            return
        indices = (off,) if tag == ord("F") else range(off // PAGE, (off + size - 1) // PAGE + 1)
        for i in indices:
            p = self.files[f].get(i)
            if p and p.read == seq and self.watched(f, p):
                self.follow.reader(self.follow.later, p.digest,
                                   max(p.success, p.completed, p.initialized), seq)

    def advance(self, data, stop, previous):
        self.follow, self.start_follow = previous, self.cursor
        self.consume(data, stop)
        if previous:
            previous.survived.update(p.digest for f, pages in self.files.items()
                                     for p in pages.values() if self.watched(f, p))
        self.follow = None


def observe(cut, history, commands):
    samples = {"buffered": Sample(commands), "io": Sample(commands)}
    counts = Counter()
    for f, pages in cut.files.items():
        if not good_file(cut, f):
            counts["unknown_pages"] += len(pages)
            continue
        length = cut.lengths[f]
        fid = complete_file(pages, length)
        for i, p in pages.items():
            if not (p.links and p.digest and p.valid and p.version < p.success):
                counts["unknown_pages"] += 1
                continue
            if p.valid < PAGE or (i + 1) * PAGE > length:
                counts["short_pages"] += 1
                continue
            done = completed(p)
            counts["conversion_pending"] += bool(p.confirmed and p.verified_io and not done)
            if fid is None:
                counts["file_unknown"] += 1
                counts["io_file_unknown"] += done
                continue
            samples["buffered"].add(p, fid, history, False)
            if done:
                samples["io"].add(p, fid, history, True)
    for label, sample in samples.items():
        counts[label] = sample.stats["W"]
        counts[label + "_zero"] = sample.stats["zero"]
    return samples, {k: counts[k] for k in (
        "unknown_pages", "short_pages", "file_unknown", "io_file_unknown", "conversion_pending",
        "buffered", "buffered_zero", "io", "io_zero")}


def readership(samples, digest, components, follow):
    """Charge reads within an identical-file group before charging across groups."""
    masks = {}
    for prefix, attr in (("", "read"), ("later_", "later")):
        if prefix and not follow:
            continue
        readers = {i: getattr(s, attr)[digest] for i, s in enumerate(samples) if digest in getattr(s, attr)}
        if len(readers) >= 2:
            bound = max(by for by, _ in readers.values())
            masks[prefix + "read"] = sum(1 << i for i in readers)
            masks[prefix + "ordered"] = sum(1 << i for i, (_, after) in readers.items() if after >= bound)
    if follow:
        masks["survived"] = sum(1 << i for i, s in enumerate(samples) if digest in s.survived)
    for mode, mask in masks.items():
        groups = sum(bool(m & mask) for m in components)
        yield "whole_" + mode, mask.bit_count() - groups
        yield "partial_" + mode, max(0, groups - 1)


def classify(samples, io, follow=False, producers=None):
    """Count participating nodes separately from removable copies, for any fanout."""
    counts = Counter()
    counts["W"] = sum(s.stats["W"] for s in samples)
    counts["A"] = sum(len(s.old) for s in samples)
    counts["N"] = sum(len(s.actors) for s in samples)
    counts["local"] = counts["W"] - counts["N"]
    counts["A_read"] = sum(len(s.old & s.read.keys()) for s in samples)
    counts["A_cross"] = counts["A"] - len(set.union(*(s.old for s in samples)))
    for sample in samples:
        for d in sample.old:
            counts["A_" + sample.actors[d][0].lower()] += 1
            if producers is not None:
                producers[sample.producers[d]]["A"] += 1
    groups = measure.connected([s.files for s in samples])
    moved = None
    if io and len(samples) == 2:
        left, right = samples
        aligned = {d for b, d in left.locations.items() if right.locations.get(b) == d}
        moved = sum(len(g) > 1 and d not in aligned for d, g in groups.items())
    for d, components in groups.items():
        members = sum(m.bit_count() for m in components)
        if producers is not None:
            roles = {s.producers[d] for s in samples if d in s.producers}
            role = next(iter(roles)) if len(roles) == 1 else "unknown"
        if members == 1:
            counts["D"] += 1
            if producers is not None:
                producers[role]["D"] += 1
            continue
        isolated = sum(m.bit_count() == 1 for m in components)
        counts["B"] += members - isolated
        counts["C"] += isolated
        if producers is not None:
            producers[role]["B"] += members - isolated
            producers[role]["C"] += isolated
        phases = {s.actors[d][0] for s in samples if d in s.actors}
        phase = next(iter(phases)) if len(phases) == 1 else "other"
        if phase == "TOOL":
            commands = {s.commands.ops[s.actors[d][1]]["command"] for s in samples if d in s.actors}
            if len(commands) > 1:
                counts["partial_tool_different"] += len(components) - 1
        # A read in two whole-file components can use page matching. Earlier
        # reads on each side do not imply simultaneous access or residency.
        for key, n in readership(samples, d, components, follow):
            counts[key] += n
            if producers is not None:
                producers[role][key] += n
        for kind, n in (("whole", members - len(components)), ("partial", len(components) - 1)):
            counts[kind] += n
            counts[kind + "_" + phase.lower()] += n
            if producers is not None:
                producers[role][kind] += n
    check(counts["local"] >= 0 and counts["N"] == sum(counts[c] for c in "ABCD")
          and counts["N"] - counts["A"] == len(groups) + counts["whole"] + counts["partial"],
          "unbalanced sibling counts")
    result = {k: counts[k] for k in ("W", "local", "N", *"ABCD", "whole", "partial")}
    for kind in ("A", "whole", "partial"):
        keys = [kind + "_" + p for p in ("tool", "score", "verify", "artifact", "other")]
        check(sum(counts[k] for k in keys) == counts[kind], "missing phase")
        result.update({k: counts[k] for k in keys + [kind + "_read"]})
    result["nonzero"] = result.pop("W")
    if follow:
        for kind in ("whole", "partial"):
            for mode in ("survived", "later_read", "later_ordered"):
                result[kind + "_" + mode] = counts[kind + "_" + mode]
    return dict(**result, different_lba=moved, A_cross=counts["A_cross"],
                partial_tool_different=counts["partial_tool_different"],
                whole_ordered=counts["whole_ordered"], partial_ordered=counts["partial_ordered"])


def checkpoints(path, meta):
    """At each path's last tool, the shared wave barrier, and after pruning."""
    phases = meta["ops"]
    tools = [op for op in phases if op["kind"] == "TOOL"]
    last = tools[-1]["end"] if tools else meta["start"]
    pruned = path.get("decision") == "prune"
    check(last <= meta["frontier"] <= meta["retire"] <= meta["end"], "wrong frontier")
    if pruned:
        check(phases[-3]["end"] <= meta["frontier"] <= phases[-2]["start"]
              and phases[-1]["end"] <= meta["retire"], "prune timing")
    else:
        check(phases[-1]["end"] <= meta["frontier"], "early frontier")
    yield "tool", last
    yield "frontier", meta["frontier"]
    if pruned:
        yield "pruned_exit", meta["retire"]


def replay_group(folder, result, roots, cursors, wave, paths):
    views = defaultdict(dict)
    tables = defaultdict(list)
    for path in paths:
        name, parent = path["id"], path["parent"]
        meta, data, proof = archive(folder, path, result["events"], cursors[parent])
        check(meta["graph"] == result["graph_id"] and meta["run_id"] == result["run_id"],
              "mixed branch archives")
        check(meta["cut"] == cursors.get(name), "changed parent cursor")
        totals, _ = scan(meta, data, None)
        proof.update(wave=wave, saved=int(bool(path["save"])), decision=path.get("decision"),
                     **{k.lower() + "_bytes": totals[k] for k in ("TOOL", "SCORE", "ARTIFACT", "VERIFY")})
        cut = FollowingCut(meta)
        commands = Commands(path, meta, result["events"])
        previous = None
        for point, stop in checkpoints(path, meta):
            cut.advance(data, stop, previous)
            if parent:
                samples, counts = observe(cut, roots.history[parent], commands)
                previous = samples["io"]
                views[point][name] = samples
                tables["coverage"].append(dict(wave=wave, parent=parent, branch=name, point=point,
                                               invalidated=cut.stats["invalidated_pages"], **counts))
        if path["save"]:
            check(meta["frontier"] <= meta["before_save"], "saving before frontier")
            cut.consume(data, meta["cut"])
            check(list(cut.markers) == list("SEZ"), "bad freeze markers")
            proof.update(verify_frozen(cut, roots.sealed[name]))
        check(not cut.stats["rq_errors"], "write request failure")
        proof.update(range_mismatches=cut.stats["range_mismatches"],
                     unpaired=cut.stats["unpaired"])
        tables["streams"].append(proof)
        del cut, data
    for decision, subset in (("saved", {p["id"] for p in paths if p["save"]}),
                             ("pruned", {p["id"] for p in paths if p.get("decision") == "prune"})):
        if 1 < len(subset) < len(views["frontier"]):
            views["frontier_" + decision] = {k: v for k, v in views["frontier"].items() if k in subset}
    for point, branches in views.items():
        if len(branches) < 2:
            continue
        for scope in ("buffered", "io"):
            follow = point in ("tool", "frontier_pruned") or (
                point == "frontier" and all(p.get("decision") == "prune" for p in paths))
            producers = defaultdict(Counter) if scope == "io" else None
            compared = classify([b[scope] for b in branches.values()], scope == "io",
                                scope == "io" and follow, producers)
            if producers is not None:
                keys = (*"ABCD", "whole", "partial", "whole_read", "partial_read",
                        "whole_ordered", "partial_ordered")
                check(all(sum(r[k] for r in producers.values()) == compared[k] for k in keys),
                      "producer balance")
                for role, values in sorted(producers.items()):
                    tables["producers"].append(dict(wave=wave, parent=paths[0]["parent"], point=point,
                        producer=role, **{k: values[k] for k in keys}))
            tables["groups"].append(dict(wave=wave, parent=paths[0]["parent"], point=point, scope=scope,
                branches=" ".join(branches), paths=len(branches), **compared))
    return tables


def init_worker(*inputs):
    # Share the large read-only ancestor sets by fork, never via a queue.
    global observations
    observations = inputs


def worker(job):
    return replay_group(*observations, *job)


def run(batch, label, workers=1):
    graph = read_graph(GRAPHS / (label + ".json"))
    folder = batch / "replay" / label / "C"
    roots = Roots()
    receipt, = measure.run(batch, label, roots)["receipts"]
    result = json.loads(measure.verified(folder / "result.json", receipt["result_sha256"]))
    cursors = {None: 0}
    for name in roots.sealed:
        cursors[name] = json.loads((folder / (name + ".json")).read_bytes())["cut"]
    jobs = []
    tables = defaultdict(list)
    for wave, w in enumerate(graph["waves"]):
        by_parent = defaultdict(list)
        for path in w["paths"]:
            by_parent[path["parent"]].append(path)
        jobs.extend((wave, paths) for paths in by_parent.values())
    inputs = folder, result, roots, cursors
    if workers == 1:
        groups = [replay_group(*inputs, *job) for job in jobs]
    else:
        with ProcessPoolExecutor(workers, mp_context=get_context("fork"), initializer=init_worker,
                                 initargs=inputs) as pool:
            groups = list(pool.map(worker, jobs))
    for group in groups:
        for key, rows in group.items():
            tables[key].extend(rows)
    modules = {r["module_sha256"] for r in tables["streams"]}
    check(len(modules) == 1, "mixed probes")
    receipt.update(module_sha256=modules.pop(), paths=len(tables["streams"]),
                   releases=sum(e["kind"] == "RELEASE" for e in result["events"]),
                   scores=sum(e["kind"] == "SCORE" for e in result["events"]))
    tables["receipts"].append(receipt)
    return tables


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("graph", choices=tuple(CAPS), nargs="+")
    parser.add_argument("--workers", type=int, default=1, help="offline groups only, default serial")
    args = parser.parse_args()
    if len(set(args.graph)) != len(args.graph) or args.workers < 1:
        parser.error("expected distinct graphs and a positive worker count")
    args.output.mkdir(exist_ok=False)
    combined = defaultdict(list)
    for label in args.graph:
        for name, rows in run(args.batch, label, args.workers).items():
            combined[name].extend(dict(graph_name=label, **r) for r in rows)
    for name, rows in combined.items():
        dump(args.output / (name + ".csv"), rows)
