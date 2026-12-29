"""Reconcile private, single-cut diagnostic receipts. Print counts only."""
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.checkpoint.probes.records import archive, SHARED_WRITE
from evaluation.checkpoint.probes.stream import PAGE, GIB, RECORD, offset
from evaluation.checkpoint.probes.writers import stable_frame
from evaluation.workloads.runner.backends import STREAM_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.main_report import cleanup_verified, verify_environment
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.policy import SMOKE
from evaluation.workloads.runner.run import read_graph


def records(meta, raw, end):
    """Count demand in TOOL windows only. Invalidations count in every window."""
    ops = iter(meta["ops"])
    op = next(ops, None)
    data = memoryview(raw)[:(end - meta["start"]) * RECORD.size]
    for cursor, row in enumerate(RECORD.iter_unpack(data), meta["start"]):
        while op and op["end"] <= cursor:
            op = next(ops, None)
        tool = bool(op and op["start"] <= cursor and op["kind"] == "TOOL")
        off, size, ino, gen, extra, tag = row
        kind = chr(tag)
        check(kind in "RFwWPTHXNVALD+-UMbQJKCISZEqjk!=?", "unknown file_rq event")
        yield kind, (ino, gen), off, size, extra, tool


def index(files, bindings):
    sizes, sources = {}, {}
    limits = {tuple(b["identity"]): b["length"] for b in bindings if b["kind"] == 0 and b["slot"]}
    for ino, gen, size, runs in files:
        check((ino, gen) not in sizes and size >= 0, "duplicate or invalid inode")
        sizes[ino, gen] = size
        end = 0
        for page, n, dev, inode, pos in runs:
            end_page = page + n
            check(page >= end and n > 0 and end_page * PAGE <= size and pos >= 0 and pos % PAGE == 0
                  and pos + n * PAGE <= limits.get((dev, inode), 0), "invalid incremental extent")
            for i in range(n):
                sources[ino, gen, page + i] = (dev, inode, pos + i * PAGE)
            end = end_page
    check(len(set(sources.values())) == len(sources), "ambiguous file aliases")
    return sizes, sources


def indices(kind, off, size):
    if kind in "+-U":
        check(0 < size <= 1 << 18, "invalid folio")
        return range(off, off + size)
    if kind in "FP":
        return (off,)
    if kind == "A":  # pgoff, length in bytes
        return range(off, off + (size + PAGE - 1) // PAGE)
    check(0 < size <= 0x7ffff000 and off + size < 1 << 63, "invalid file I/O")
    return range(off // PAGE, (off + size - 1) // PAGE + 1)


class Cache:
    """Track a matched add/remove pair. A bare miss never establishes eviction."""
    def __init__(self, parent=None):
        self.resident = parent.resident.copy() if parent else {}
        self.lost = parent.lost.copy() if parent else set()
        self.born = {}
        self.tool_lost = set()
        self.child = bool(parent)

    def event(self, key, kind, pfn, tool=False):
        old = self.resident.pop(key, None)
        self.born.pop(key, None)
        if kind == "+":
            self.resident[key] = pfn
            if self.child:
                self.born[key] = "refill" if key in self.lost else "unknown"
                if tool and key in self.tool_lost:
                    self.born[key] = "tool_refill"
        self.tool_lost.discard(key)
        if kind == "-" and old == pfn:
            self.lost.add(key)
            if tool and self.child:
                self.tool_lost.add(key)
        else:
            self.lost.discard(key)


def parent(rows, sizes, sources):
    cache, written, touched, excluded = Cache(), set(), set(), set()
    pending = {}
    for kind, f, off, size, extra, tool in rows:
        if f not in sizes:
            continue
        if kind in "THXNV":
            # Allow initial creation/truncation only before observed page history.
            if f in touched:
                excluded.add(f)
        elif kind == "A" and extra & SHARED_WRITE == SHARED_WRITE:
            excluded.add(f)
        elif kind in "+-U":
            touched.add(f)
            for i in indices(kind, off, size):
                cache.event((*f, i), kind, extra + i - off)
        elif kind == "w" and tool:
            # Match contiguous successful write_end fragments to write_iter.
            # An ambiguous write order disqualifies the entire file.
            touched.add(f)
            start, end = pending.get(f, (off, off))
            if (off != end or not 0 < size <= PAGE - off % PAGE
                    or cache.resident.get((*f, off // PAGE)) != extra):
                excluded.add(f)
            pending[f] = (start, off + size)
        elif kind == "W" and tool:
            touched.add(f)
            if pending.pop(f, None) != (off, off + size) or extra:
                excluded.add(f)
            written.update((*f, i) for i in indices(kind, off, size))
        elif kind == "P" or kind in "wW" and not tool:
            excluded.add(f)
    excluded.update(pending)
    live = {k: sources[k] for k in written if k in sources and k[:2] not in excluded}
    tail = sum(0 < sizes[k[:2]] - k[2] * PAGE < PAGE for k in written)
    hot = len(live.keys() & cache.resident.keys())
    missing = len(live.keys() & cache.lost)
    counts = dict(written=len(written), tail=tail, excluded=len(written) - len(live) - tail,
                  eligible=len(live), ordinary=hot, evicted=missing, unknown=len(live) - hot - missing)
    return live, cache, counts


def child(rows, live, inherited, bindings):
    """Accept only the version that survived the cut. Refills can precede demand."""
    by_source = {v: k for k, v in live.items()}
    bound = {(b["binding"], b["generation"]): b for b in bindings if b["kind"] == 0}
    files = defaultdict(set)
    for k in live:
        files[k[:2]].add(k[2])
    cache = Cache(inherited)
    demand, dax, refill, at_sample, modified = set(), set(), set(), {}, set()
    tool_refill, dax_refill, tool_dax, copied = set(), set(), set(), set()
    tool_evicted, hot_read, read_then_lost = set(), set(), set()
    tool_copy = set()
    reread, dax_reread, dax_recopy = set(), set(), set()
    for kind, f, off, size, extra, tool in rows:
        if kind == "D" and tool and extra in (1, 2):
            b = bound.get(f)
            check(b and off % PAGE == size % PAGE == 0 and size > 0 and (extra == 1 or size == PAGE)
                  and b["offset"] <= off and off + size <= b["offset"] + b["length"],
                  "foreign DAX request")
            if b["slot"]:
                for x in range(off, off + size, PAGE):
                    key = by_source.get((*b["identity"], x - b["offset"]))
                    if key is not None and key not in modified:
                        demand.add(key)
                        dax.add(key)
                        # D1 covers copied bytes rounded to pages. D2 records
                        # the fault target before PTE publication, never neighbors.
                        if key in cache.lost:
                            dax_refill.add(key)
                            if extra == 1:
                                copied.add(key)
                            if key in read_then_lost:
                                dax_reread.add(key)
                                if extra == 1:
                                    dax_recopy.add(key)
                            if key in cache.tool_lost:
                                tool_dax.add(key)
                                if extra == 1:
                                    tool_copy.add(key)
            continue
        if f not in files or kind not in "THXNVwWPA+-URF":
            continue
        if kind == "A" and extra & SHARED_WRITE != SHARED_WRITE:
            continue
        if kind in "RF" and (not tool or kind == "R" and extra):
            continue
        for i in files[f] if kind in "THXNV" else indices(kind, off, size):
            k = (*f, i)
            if k not in live or k in modified:
                continue
            if kind in "+-U":
                # Keep only a direct inherited R/F -> matching - -> D or
                # R/F -> matching - -> + -> R/F chain for the reread counts.
                if kind == "-" and k in at_sample and at_sample[k] == (extra + i - off, "inherited"):
                    read_then_lost.add(k)
                elif kind != "+" or k not in cache.lost:
                    read_then_lost.discard(k)
                cache.event(k, kind, extra + i - off, tool)
                if k in cache.tool_lost:
                    tool_evicted.add(k)
                at_sample.pop(k, None)
            elif kind in "RF":
                demand.add(k)
                if k in cache.resident:
                    state = cache.born.get(k, "inherited")
                    if state == "inherited":
                        hot_read.add(k)
                    if state in ("refill", "tool_refill"):
                        refill.add(k)
                        if k in read_then_lost:
                            reread.add(k)
                        if state == "tool_refill":
                            tool_refill.add(k)
                    at_sample[k] = (cache.resident[k], state)
            else:
                modified.add(k)
                at_sample.pop(k, None)
    hot = {k for k, (_, state) in at_sample.items() if state == "inherited"}
    resident = [pfn for k, pfn in cache.resident.items() if k in live and k not in modified]
    check(len(set(resident)) == len(resident), "ambiguous guest frame")
    return dict(demand=demand, dax=dax, refill=refill, at_sample=at_sample, modified=modified, hot=hot,
                tool_evicted=tool_evicted, hot_read=hot_read,
                reread=reread, dax_reread=dax_reread, dax_recopy=dax_recopy,
                tool_copy=tool_copy, tool_refill=tool_refill, dax_refill=dax_refill, tool_dax=tool_dax, dax_copy=copied)


def pairing(keys, left, right):
    paired = keys & left.keys() & right.keys()
    same = sum(left[k] == right[k] for k in paired)
    return dict(pages=len(keys), same=same, distinct=len(paired) - same, unknown=len(keys) - len(paired))


def comparisons(scans, ordinary, mapped, cache):
    """Use one version per host frame. Mixed pairs look up the actual path on each side."""
    owners = {}
    for sample in (*ordinary, *mapped):
        for key, pfn in sample.items():
            check(pfn > 0 and owners.setdefault(pfn, key) == key, "ambiguous host frame")
    a, b = scans
    both = a["demand"] & b["demand"]
    reloaded = a["refill"] & b["refill"]
    rebuilt = a["dax_refill"] & b["dax_refill"]
    # Only count the refilled incarnation if a demand for it survived to the sample.
    refills = [{k: v for k, v in sample.items()
                if k not in s["refill"] or s["at_sample"][k][1] in ("refill", "tool_refill")}
               for s, sample in zip(scans, ordinary)]
    narrow = [{k: v for k, v in sample.items() if s["at_sample"][k][1] == "tool_refill"}
              for s, sample in zip(scans, ordinary)]
    hot_and_narrow = [sample | {k: v for k, v in ram.items() if k in s["hot"]}
                      for s, sample, ram in zip(scans, narrow, ordinary)]
    mixed = [{k: v for k, v in ram.items() if k in s["hot"]}
             | {k: v for k, v in dax.items() if k in s["dax_refill"]}
             for s, ram, dax in zip(scans, ordinary, mapped)]

    def with_hot(field):
        return (a[field] & b["hot"]) | (b[field] & a["hot"])

    return dict(both=len(both), union=len(a["demand"] | b["demand"]),
                ordinary=pairing(both, *ordinary), both_refilled=pairing(reloaded, *refills),
                lost_after_cut=pairing(reloaded & cache.resident.keys(), *refills),
                absent_at_cut=pairing(reloaded & cache.lost, *refills),
                tool_both_refilled=pairing(a["tool_refill"] & b["tool_refill"], *narrow),
                one_refilled=pairing(both & (a["refill"] ^ b["refill"]), *refills),
                refill_and_inherited=pairing(with_hot("refill"), *refills),
                tool_refill_and_inherited=pairing(with_hot("tool_refill"), *hot_and_narrow),
                both_inherited=pairing(a["hot"] & b["hot"], *ordinary),
                dax=pairing(a["dax"] & b["dax"], *mapped),
                both_dax_refilled=pairing(rebuilt, *mapped),
                dax_lost_after_cut=pairing(rebuilt & cache.resident.keys(), *mapped),
                dax_absent_at_cut=pairing(rebuilt & cache.lost, *mapped),
                both_dax_copied=pairing(a["dax_copy"] & b["dax_copy"], *mapped),
                tool_both_dax_refilled=pairing(a["tool_dax"] & b["tool_dax"], *mapped),
                both_read_before_loss=len((a["reread"] & b["reread"]) | (a["dax_reread"] & b["dax_reread"])),
                both_read_before_dax_copy=pairing(a["dax_recopy"] & b["dax_recopy"], *mapped),
                one_dax_refilled=pairing(both & (a["dax_refill"] ^ b["dax_refill"]), *mixed),
                dax_and_inherited=pairing(with_hot("dax_refill"), *mixed),
                tool_dax_and_inherited=pairing(with_hot("tool_dax"), *mixed))


def frames(folder, name, meta, child_state):
    sample = meta["sample"]
    check(meta["ops"][-1]["end"] <= sample["start"] <= sample["end"] <= meta["sources_end"]
          <= meta["end"] and len(sample["rounds"]) == 2, "invalid PFN window")
    return read_frames(folder, name, sample, child_state)


def read_frames(folder, name, sample, child_state):
    sweeps = []
    for i, r in enumerate(sample["rounds"]):
        raw = (folder / f"{name}.pm{i}").read_bytes()
        check(len(raw) == 4*GIB // PAGE * 8 and sha256(raw).hexdigest() == r["sha256"],
              "invalid RAM sample")
        sweeps.append(raw)
    result = {}
    for key, (pfn, _) in child_state["at_sample"].items():
        check(offset(pfn) < 4 * GIB, "guest frame outside RAM")
        if frame := stable_frame(sweeps, pfn):
            result[key] = frame
    return result


def report(folder):
    folder = Path(folder)
    receipt = (folder / "result.json").read_bytes()
    result = json.loads(receipt)
    events = result["events"]
    save, = [e for e in events if e["kind"] == "SNAPSHOT"]
    capture = save["dax"]["capture"]
    raw = (folder / "refill.json").read_bytes()
    check(sha256(raw).hexdigest() == save["refill_sha256"], "changed refill evidence")
    evidence = json.loads(raw)
    arm, root = evidence["arm"], evidence["parent"]
    children = evidence["children"]
    check(result["status"] == "PASS" and result["service_cleanup"]["verified"]
          and arm == result["variant"] and arm in ("S", "M") and not result["reclaim"]
          and result["run_id"] == evidence["run_id"] and root == save["branch_id"]
          and not capture["handoff_enabled"] and capture["guest_root"]["incremental_dax"] is (arm == "M")
          and len(set(children)) == 2 and len(children) == 2
          and sorted(children) == sorted(e["branch_id"] for e in events if e["kind"] == "FORK"
                                         and e["parent_branch_id"] == root), "unexpected diagnostic run")
    graph = read_graph(SMOKE)
    target = json.loads((folder.parents[2] / "target.json").read_bytes())
    check(result["graph_id"] == graph["digest"] and result["wait"] == "zero" and cleanup_verified(result)
          and result["pre_run_backing_resident_bytes"] == 0 and not result["switches"]
          and int(result["memory_limits"]["memory.max"]) == 12 * GIB
          and not any(result[k]["max"] for k in ("cg_events", "memory_events"))
          and verify_environment(folder, graph, target, result) == STREAM_BUILD, "unexpected replay setup")
    verify_events(graph, result)

    def load(name, owner, start):
        path = dict(id=name, parent=owner, save=name if owner is None else None)
        meta, data, proof = archive(folder, path, events, start)
        check(meta["run_id"] == evidence["run_id"]
              and proof["metadata_sha256"] == evidence["metadata"][name], "mixed page archive")
        return meta, data

    base, data = load(root, None, 0)
    bindings = capture["bindings"]
    live, cache, counts = parent(records(base, data, base["cut"]), *index(evidence["files"], bindings))
    scans, ordinary = [], []
    for name in children:
        meta, data = load(name, root, base["cut"])
        check(meta["module_sha256"] == base["module_sha256"], "mixed probes")
        state = child(records(meta, data, meta["sources_end"]), live, cache, bindings)
        scans.append(state)
        ordinary.append(frames(folder, name, meta, state))
    sources = {v: k for k, v in live.items()}
    mapped = [{}, {}]
    for d, i, pos, left, right in evidence["frames"]:
        key = sources.get((d, i, pos))
        for n, frame in enumerate((left, right)):
            if frame and key is not None and key not in scans[n]["modified"]:
                check(key not in mapped[n], "duplicate source frame")
                mapped[n][key] = frame
    check(arm == "M" or not any(s["dax"] for s in scans), "unexpected incremental DAX on S")
    fields = ("demand", "hot_read", "tool_evicted", "refill", "tool_refill", "dax", "dax_refill",
              "tool_dax", "dax_copy", "at_sample")
    return dict(arm=arm, graph=result["graph_id"], build=result["build_id"], module=base["module_sha256"],
                result_sha256=sha256(receipt).hexdigest(), during="during" in meta,
                parent=counts, children={k: {field: len(s[field]) for field in fields}
                                         | dict(ordinary_frames=len(ram), dax_frames=len(s["dax"] & dax.keys()))
                                         for k, s, ram, dax in zip(children, scans, ordinary, mapped)},
                **comparisons(scans, ordinary, mapped, cache))


if __name__ == "__main__":
    import sys
    print(json.dumps([report(p) for p in sys.argv[1:]], indent=2))
