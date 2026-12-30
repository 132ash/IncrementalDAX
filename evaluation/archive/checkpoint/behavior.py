"""Recover only the opt19 application paths from opt17's archived guest streams."""

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import file_digest, sha256
import json
from pathlib import Path
import subprocess
import tarfile

import numpy as np

from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.workloads.runner.engine import validate
from evaluation.workloads.runner.metrics import dump, percentile, verify_events
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.events import check

from evaluation.archive.checkpoint.behavior_reads import rereads, save_ranges, snapshot

CASES = {
    "trace-patr-C": ("django-patr", ("g0r2", "g1r2", "g2r0", "g2r1")),
    "trace-bpo-C": ("ruff-bpo", ("trunk1", "trunk2")),
}
FIELDS = np.dtype([("off", "<u8"), ("size", "<u8"), ("ino", "<u4"), ("gen", "<u4"),
                   ("extra", "<u4"), ("tag", "<u4")])
TAGS = "RWFAPHLU+-TXND"
MUTATIONS = "WNHTXLP"


def streams(archive, names):
    """Read only the six named members in memory. Never unpack the private archive."""
    selected = {}
    with subprocess.Popen(["zstd", "-dc", archive], stdout=subprocess.PIPE) as process:
        with tarfile.open(fileobj=process.stdout, mode="r|", bufsize=1 << 20) as source:
            for entry in source:
                if entry.name in names:
                    check(entry.isfile() and entry.name not in selected and entry.size % RECORD.size == 0,
                          "invalid event stream member")
                    selected[entry.name] = source.extractfile(entry).read()
        while process.stdout.read(1 << 20):
            pass
        check(not process.wait() and selected.keys() == names, "incomplete diagnostic archive")
    return selected


def overlap(parent, child):
    """Locate the inherited cache-removal prefix even if the logger skipped a ring half."""
    if parent is None:
        return 0
    anchor = child[:32 * RECORD.size]
    pos = parent.find(anchor)
    check(pos >= 0 and pos % RECORD.size == 0 and parent.find(anchor, pos + 1) < 0,
          "ambiguous inherited prefix")
    n = min(len(parent) - pos, len(child)) // RECORD.size
    lo = 0
    while lo < n:
        mid = (lo + n + 1) // 2
        if parent[pos:pos + mid * RECORD.size] == child[:mid * RECORD.size]:
            lo = mid
        else:
            n = mid - 1
    return lo


def windows(rows, events, inherited):
    """Enumerate all nonoverlapping cursor choices consistent with the receipts.

    Raw read or DAX events can be indistinguishable at a command boundary.
    Identify writes only when *every* possible cursor gives the same mutation
    positions, keeping the uncertainty in raw cursors visible.
    """
    tags = rows["tag"]
    check(set(np.unique(tags)) <= set(map(ord, TAGS)), "unrecognized probe event")
    counts = [sum(e["pages"].get(t, 0) for t in TAGS) for e in events]
    slack = len(rows) - inherited - sum(counts)
    check(slack >= 0, "short event stream")
    starts = [np.arange(slack + 1) + inherited + sum(counts[:i]) for i in range(len(counts))]

    def match(name, values):
        sums = np.empty(len(values) + 1, dtype=np.uint64)
        sums[0] = 0
        np.cumsum(values, dtype=np.uint64, out=sums[1:])
        for i, event in enumerate(events):
            at = starts[i]
            starts[i] = at[sums[at + counts[i]] - sums[at] == event["pages"].get(name, 0)]

    for tag in TAGS:
        match(tag, tags == ord(tag))
    for tag in "RW":
        match(tag + "_bytes", (tags == ord(tag)) * rows["size"])
    for kind in (1, 2, 3):
        match(f"dax{kind}_bytes", (tags == ord("D")) * (rows["extra"] == kind) * rows["size"])

    # Earliest feasible predecessor, latest feasible successor. A cursor
    # between the two can be extended to a complete sequence of commands.
    for i, at in enumerate(starts):
        if i:
            starts[i] = at[at >= starts[i-1][0] + counts[i-1]]
        check(len(starts[i]), "no matching tool window")
    for i in reversed(range(len(starts) - 1)):
        starts[i] = starts[i][starts[i] + counts[i] <= starts[i+1][-1]]
    # probe.c stores VM_SHARED | VM_WRITE in A.extra. Keep P events separately.
    mutable = np.flatnonzero(np.isin(tags, list(map(ord, MUTATIONS))) |
                             ((tags == ord("A")) & ((rows["extra"] & 10) == 10)))
    for event, at, count in zip(events, starts, counts, strict=True):
        lo, hi = int(at[0]), int(at[-1])
        a, b, c, d = np.searchsorted(mutable, [lo, hi, lo + count, hi + count])
        unique = a == b and c == d
        data = rows[mutable[a:c]].tobytes() if unique else None
        info = dict(cursor_choices=len(at), start_min=lo, start_max=hi, records=count,
                    mutations_known=unique, mutation_sha256=sha256(data).hexdigest() if unique else None)
        yield event, info, data


def insert(intervals, start, stop):
    """Merge a half-open interval and return the exact overlap with earlier bytes."""
    i = bisect_left(intervals, (start,))
    if i and intervals[i - 1][1] >= start:
        i -= 1
    j, repeated = i, 0
    while j < len(intervals) and intervals[j][0] <= stop:
        left, right = intervals[j]
        repeated += min(right, stop) - max(left, start)
        start, stop = min(left, start), max(right, stop)
        j += 1
    intervals[i:j] = [(start, stop)]
    return repeated


def ceil_page(pos):
    return (pos + PAGE - 1) // PAGE


@dataclass
class File:
    size: int | None = None
    category: str = "other"
    born: bool = False
    truncated: bool = False
    freed: bool = False
    uncertain: bool = False
    writes: int = 0
    total: int = 0
    prev_end: int | None = None
    prev_event: str | None = None
    spans: list = field(default_factory=list)
    whole: list = field(default_factory=list)
    touched: list = field(default_factory=list)
    writer: dict = field(default_factory=dict)

    def update(self, kind, off):
        if kind == "N":
            check(not (self.born or self.writes or self.freed), "reused inode and generation")
            self.born, self.category, self.size = True, "new", off
        elif kind in ("T", "X"):
            self.freed |= kind == "X"
            self.truncated |= kind == "T"
            self.category = "truncated"
            self.size = 0 if self.freed else off
            self.spans = [(a, min(b, self.size)) for a, b in self.spans if a < self.size]
            self.whole = [(a, min(b, self.size // PAGE)) for a, b in self.whole if a < self.size // PAGE]
            self.writer = {i: eid for i, eid in self.writer.items() if i < ceil_page(self.size)}
            self.touched.clear()
            for a, b in self.spans:
                insert(self.touched, a // PAGE, ceil_page(b))
        elif kind in ("H", "P"):
            self.uncertain = True
            self.size = None
        elif kind == "A":  # Only shared writable mappings reach this method.
            self.uncertain = True

    def write(self, event, off, length, direct, stats):
        end = off + length
        check(not self.freed and length > 0 and end < 1 << 60, "invalid successful write")
        self.uncertain |= direct
        self.total += length
        self.writes += 1
        if self.size is None:
            stats["unknown_eof_bytes"] += length
        else:
            overlap = max(0, min(self.size, end) - off)
            stats["below_eof_bytes"] += overlap
            stats["growth_bytes"] += length - overlap
            self.uncertain |= end > self.size
            self.size = max(self.size, end)
        stats["W_bytes"] += length
        stats[self.category + "_bytes"] += length
        stats["born_bytes"] += length * self.born
        overlap = insert(self.spans, off, end)
        stats["repeat_bytes"] += overlap
        stats["repeat_calls"] += bool(overlap)
        stats["page_visits"] += ceil_page(end) - off // PAGE
        self.writer.update(dict.fromkeys(range(off // PAGE, ceil_page(end)), event))
        stats["repeat_visits"] += insert(self.touched, off // PAGE, ceil_page(end))
        first, last = ceil_page(off), end // PAGE
        if first < last:
            stats["full_visits"] += last - first
            insert(self.whole, first, last)
        if self.prev_end is not None:
            prefix = "" if self.prev_event == event else "cross_"
            stats[prefix + "pairs"] += 1
            if off == self.prev_end:
                stats[prefix + "adjacent"] += 1
                stats[prefix + "adjacent_bytes"] += length
        self.prev_event, self.prev_end = event, end

    def final(self):
        pages = self.touched
        full = sum(max(0, stop // PAGE - ceil_page(start)) for start, stop in self.spans)
        whole = sum(stop - start for start, stop in self.whole)
        tail = bool(pages and self.size and self.size % PAGE and pages[-1][1] == ceil_page(self.size))
        runs = [stop - start for start, stop in pages]
        check(whole <= full <= sum(runs) - tail, "inconsistent page coverage")
        stable = not (self.born or self.truncated or self.freed or self.uncertain)
        return dict(live_pages=sum(runs), merged_full=full, single_full=whole, tail_pages=int(tail),
                    d_upper_pages=whole if stable else 0,
                    live_bytes=sum(b - a for a, b in self.spans)), runs


METRICS = ("W W_bytes new_bytes truncated_bytes other_bytes born_bytes growth_bytes below_eof_bytes "
           "unknown_eof_bytes pairs adjacent adjacent_bytes repeat_bytes repeat_calls "
           "page_visits repeat_visits full_visits N T T_zero X L replaced H A P direct").split()


def summarize(aligned, inherited_sizes):
    files, actions, total = {}, [], Counter()
    for event, cursor, raw in aligned:
        stats = Counter()
        for off, size, ino, gen, extra, tag in RECORD.iter_unpack(raw):
            key, kind = (ino, gen), chr(tag)
            if key not in files:
                files[key] = File(size=inherited_sizes.get(key))
            f = files[key]
            stats[kind] += 1
            if kind == "W":
                stats["direct"] += bool(extra)
                f.write(event["event_id"], off, size, bool(extra), stats)
            else:
                if kind == "L":
                    stats["replaced"] += bool(extra)
                if kind == "T":
                    stats["T_zero"] += off == 0
                f.update(kind, off)
        fields = ["W", "W_bytes", "N", "T", "X", "L", "H", "P"]
        if event["kind"] == "TOOL":
            fields += ["new_bytes", "truncated_bytes", "other_bytes"]
        check(all(stats[k] == event["pages"].get(k, 0) for k in fields), "write replay diverged")
        actions.append(dict(cursor, **{k: stats[k] for k in METRICS}))
        total.update(stats)
    for metric in ("pairs", "adjacent", "adjacent_bytes"):
        total[metric] += total["cross_" + metric]
    result = {k: total[k] for k in METRICS}
    sizes = inherited_sizes.copy()
    run_lengths, grouped = [], defaultdict(Counter)
    for key, f in files.items():
        if f.freed:
            sizes.pop(key, None)
        else:
            sizes[key] = f.size
        if not f.writes:
            continue
        group = grouped[("new" if f.born else "truncated" if f.truncated else "other", f.freed)]
        summary, runs = f.final()
        group.update(summary)
        group.update(files=1, writes=f.writes, bytes=f.total, runs=len(runs))
        run_lengths.extend(runs)
    counts = sum(grouped.values(), Counter())
    for k in ("files", "live_pages", "single_full", "merged_full", "tail_pages",
              "live_bytes", "runs", "d_upper_pages"):
        result[k] = counts[k]
    check(counts["writes"] == result["W"] and counts["bytes"] == result["W_bytes"]
          and result["pairs"] == result["W"] - result["files"], "inconsistent file totals")
    result.update(run_p50=percentile(run_lengths, .5), run_p95=percentile(run_lengths, .95),
                  max_run=max(run_lengths, default=None))
    return result, actions, grouped, Counter(run_lengths), sizes, files


def analyze(case, receipt, graph, binary, tables, audit):
    validate(graph)
    verify_events(graph, receipt, page_trace=True)
    check(receipt["status"] == "PASS" and receipt["service_cleanup"]["verified"]
          and receipt["wait"] == "zero" and receipt["variant"] == "C"
          and receipt["graph_id"] == graph["digest"], "unexpected opt17 run")
    app, branches = CASES[case]
    paths = {p["id"]: p for wave in graph["waves"] for p in wave["paths"]}
    previous, sizes = {None: None}, {None: {}}
    views = {None: {}}
    tool_ids = {e["event_id"] for e in receipt["events"] if e["kind"] == "TOOL"}
    for name in branches:
        path = paths[name]
        parent = path["parent"]
        events = [e for e in receipt["events"] if e["branch_id"] == name]
        ops = [e for e in events if e["kind"] in ("TOOL", "SCORE", "ARTIFACT", "VERIFY")]
        saves = [e for e in events if e["kind"] == "SNAPSHOT"]
        check(len(saves) == int(bool(path["save"])) and events[0].get("parent_branch_id") == parent,
              "changed branch shape")
        cut = saves[0]["start_ns"] if saves else None
        vm = events[0]["sandbox_id"]
        check(all(e["sandbox_id"] == vm for e in ops), "changed VM")
        raw = binary[case + "/" + vm + ".bin"]
        inherited = overlap(previous[parent], raw)
        previous[name] = raw
        rows = np.frombuffer(raw, dtype=FIELDS)
        check(np.all(rows["tag"][:inherited] == ord("-")), "unexpected inherited prefix")
        aligned = list(windows(rows, ops, inherited))
        known = all(c["mutations_known"] for _, c, _ in aligned)
        key = dict(graph=app, branch=name)
        outside = rows["tag"] == ord("W")
        tables["sources"].append(dict(key, **audit, parent=parent, vm=vm, records=len(rows),
            stream_sha256=sha256(raw).hexdigest(), inherited=inherited, mutations_known=known,
            outside_writes=int(np.count_nonzero(outside)) - sum(e["pages"].get("W", 0) for e in ops)))
        if not known:
            # Do not pick one of several possible file histories.
            tables["branches"].append(dict(key, mutations_known=False))
            sizes[name] = {}
            views[name] = None
            continue
        summary, actions, grouped, lengths, sizes[name], files = summarize(aligned, sizes[parent])
        # Check there is no unmatched lifecycle change or control write to an
        # action file that would invalidate the end-of-branch logical union.
        for _, cursor, _ in aligned:
            start = cursor["start_min"]
            outside[start:start + cursor["records"]] = False
        extra = rows[outside]
        check(not any((x["ino"], x["gen"]) in files or (x["ino"], x["gen"]) in (views[parent] or {})
                      for x in extra)
              and all(np.count_nonzero(rows["tag"] == ord(t)) == summary[t] for t in "NTXLHP"),
              "out-of-window mutation affects application history")
        tables["sources"][-1]["outside_bytes"] = int(extra["size"].sum())
        tables["branches"].append(dict(key, mutations_known=True, checkpoint=bool(cut), **summary))
        for event, values in zip(ops, actions, strict=True):
            tables["tools"].append(dict(key, event=event["event_id"], op=event["index"],
                kind=event["kind"], start_ns=event["start_ns"], end_ns=event["end_ns"],
                end_to_cut_ns=cut - event["end_ns"] if cut else None,
                start_to_cut_ns=cut - event["start_ns"] if cut else None, **values))
        for (group, freed), stats in sorted(grouped.items()):
            tables["files"].append(dict(key, origin=group, freed=freed, **stats))
        for length, runs in sorted(lengths.items()):
            tables["runs"].append(dict(key, length=length, runs=runs, pages=length * runs))
        observations = {}
        if parent:
            edge = dict(key, parent=parent)
            if views[parent] is None:
                tables["rereads"].append(dict(edge, aligned=False))
                observations = None
            else:
                observations = rereads(views[parent], raw, aligned, tool_ids, edge, tables)
        if any(paths[b]["parent"] == name for b in branches):
            valid = observations is not None and not any(summary[t] for t in ("H", "P", "A"))
            views[name] = snapshot(name, files, observations) if valid else None


def export(root, out):
    archive = root / "records/diagnostics.tar.zst"
    with archive.open("rb") as f:
        archive_digest = file_digest(f, "sha256").hexdigest()
    checks = dict(line.split()[::-1] for line in (root / "records/receipts.sha256").read_text().splitlines())
    names, inputs = set(), {}
    for case, (app, branches) in CASES.items():
        graph = json.loads((GRAPHS / f"{app}.json").read_bytes())
        member = case + "/result.json"
        raw = (root / member).read_bytes()
        digest = sha256(raw).hexdigest()
        check(checks[member] == digest, "changed opt17 receipt")
        receipt = json.loads(raw)
        for e in receipt["events"]:
            if e["kind"] in ("START", "FORK") and e["branch_id"] in branches:
                names.add(case + "/" + e["sandbox_id"] + ".bin")
        audit = dict(case=case, run_id=receipt["run_id"], graph_id=receipt["graph_id"],
                     receipt_sha256=digest, archive_sha256=archive_digest)
        inputs[case] = receipt, graph, audit
    binary = streams(archive, names)
    tables = defaultdict(list)
    for case, (receipt, graph, audit) in inputs.items():
        analyze(case, receipt, graph, binary, tables, audit)
    out.mkdir(parents=True, exist_ok=True)
    save_ranges(out / "behavior_ranges.csv.gz", tables.pop("ranges", []))
    for label, data in tables.items():
        dump(out / f"behavior_{label}.csv", data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    export(args.root, args.out)
