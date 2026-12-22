"""Join the original W traces to ordinary I/O, handoff samples and descendant reads."""
import argparse
from collections import Counter, defaultdict
import csv
from importlib import import_module
from itertools import chain
import json
from pathlib import Path

from evaluation.checkpoint.pages import RECORD as SAMPLE
from evaluation.checkpoint.probes.records import archive, reread
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.report import validate_cell
from evaluation.checkpoint.run import fragment
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump

w = import_module("improvements.page-cache-ownership.scripts.opportunity")
analysis = import_module("improvements.page-cache-ownership.scripts.analyze")
demand_offsets = import_module("improvements.file-lifecycle.scripts.edges").demand_offsets
PUBLISHED = Path(__file__).resolve().parents[2] / "page-cache-ownership/results"
DELAYED = w.DIRTY | w.BH_DIRTY | w.DELAY | w.VALID | w.EXCLUSIVE


class Page(w.Page):
    __slots__ = ("added", "first", "first_bytes", "changed")

    def write(self, seq, offset, count, pfn):
        if not self.version:
            self.added, self.first, self.first_bytes, self.changed = 0, seq, count, False
        else:
            # The shared decoder resets replaced on every write_end.
            self.changed |= self.replaced or pfn != self.pfn
        super().write(seq, offset, count, pfn)


class Cut(w.Cut):
    page_type = Page

    def __init__(self):
        super().__init__()
        self.adds = defaultdict(dict)
        self.first = {}
        self.invalid = Counter()

    def drop(self, f, reason):
        self.adds.pop(f, None)
        if reason == "invalidated":
            for p in self.files.get(f, {}).values():
                if p.prior_io or p.error:
                    self.invalid["unknown"] += 1
                elif not p.bio:
                    self.invalid["no_bio_seen"] += 1
                elif p.verified_io:
                    self.invalid["completed"] += 1
                else:
                    self.invalid["unknown"] += 1
        super().drop(f, reason)

    def event(self, seq, row, app):
        super().event(seq, row, app)
        off, size, ino, gen, extra, tag = row
        f = ino, gen
        if tag == ord("+") and self.classes.get(f) == "new" and size == 1:
            if off not in self.files.get(f, {}):
                self.adds[f][off] = seq, extra
        elif tag in (ord("-"), ord("U")) and f in self.adds:
            for index in range(off, off + size):
                self.adds[f].pop(index, None)
        elif tag == ord("w") and app:
            index = off // PAGE
            p = self.files[f][index]
            if p.first == seq:
                added, pfn = self.adds.get(f, {}).pop(index, (0, None))
                if pfn == p.pfn:
                    p.added = added
                    # Keep the original object even if the page is later invalidated.
                    self.first.setdefault("first", ((*f, index), p))
                    if off == 0 and size == PAGE:
                        self.first.setdefault("first_full_head", ((*f, index), p))


def ordinary(p):
    """A full ordinary write disproves reference-only submission. Absence is unknown."""
    if p.verified_io and p.mapping == p.sector and 0 < p.allocated < p.bio:
        return "ordinary"
    return "unknown"


def exclusion(cut, key, p):
    """Partition full delayed pages in event order. A surviving page is still W."""
    if cut.classes.get(key[:2]) != "new":
        return "not_new"
    if not p.added or p.changed or p.replaced:
        return "frame_unconfirmed"
    if cut.inodes[key[:2]][2] or p.state != DELAYED or p.disk:
        return "guest_busy"
    if (p.prior_io or not p.version < p.census <= cut.end < p.allocated or p.attrs != 7
            or p.conversion != 1 or ordinary(p) != "ordinary" or p.initialized <= p.completed):
        return "order_unconfirmed"
    return "observed"


def read_keys(stream, pages, middle=None):
    """Use mutations in the intermediate frozen prefix but only the final VM's actions."""
    meta, data = stream
    rows = RECORD.iter_unpack(data)
    if middle:
        prev, prefix = middle
        check(prev["cut"] == meta["start"] and not prev["missed"], "broken lineage")
        length = (prev["cut"] - prev["start"]) * RECORD.size
        rows = chain(RECORD.iter_unpack(memoryview(prefix)[:length]), rows)
        meta = dict(meta, start=prev["start"])
    return reread(rows, meta, pages)


def retired(middle, keys):
    """Subgroup truncated to zero and freed in the intermediate frozen prefix."""
    meta, data = middle
    length = (meta["cut"] - meta["start"]) * RECORD.size
    truncated, freed = set(), set()
    for off, _, ino, gen, _, tag in RECORD.iter_unpack(memoryview(data)[:length]):
        f = ino, gen
        if tag == ord("T") and not off:
            truncated.add(f)
        if tag == ord("X") and f in truncated:
            freed.add(f)
    return {k for k in keys if k[:2] in freed}


def samples(folder, branch, result, capture, pages):
    bindings = {(s["binding"], s["generation"]): s for s in capture["bindings"]
                if not s["kind"] and s["slot"]}
    matched, repeated, unknown = {}, set(), set()
    raw = (folder / (branch + ".bin")).read_bytes()
    rows = result["next_samples"][branch]["pages"]
    for row, record in zip(rows, SAMPLE.iter_unpack(raw), strict=True):
        key = row["ino"], row["igen"], row["index"]
        p = pages.get(key)
        if (p is None or not row["installed"] or record[4] != p.pfn * PAGE
                or row["sector"] != p.sector or not row["sector_match"] or not row["source_match"]):
            continue
        s = bindings[row["binding"], row["generation"]]
        offset = row["offset"] - s["offset"]
        check(0 <= offset <= s["length"] - PAGE and not offset % PAGE and key not in matched,
              "invalid or repeated sample")
        matched[key] = (*s["identity"], offset)
        if row["ram_target_bytes"] == PAGE:
            check(row["ram_record"] == "payload" and row["ram_sha256"] == row["original_sha256"],
                  "inconsistent RAM evidence")
            repeated.add(key)
        elif row["ram_target_bytes"] is None:
            unknown.add(key)
    return matched, repeated, unknown


def summarize(folder, result, streams, captures, branch, cut, pages, tables):
    children = [b for b, (m, _) in streams.items() if m["parent"] == branch and m["ops"]]
    reads = {b: read_keys(streams[b], pages) for b in children}
    matched, repeated, ambiguous = samples(folder, branch, result, captures[branch], pages)
    targets = dict(cut.first)
    if "first_full_head" in targets and targets["first"][1] is targets["first_full_head"][1]:
        targets = {"first_and_full_head": targets["first"]}
    pyc = None
    if branch == "g1r2":
        key = analysis.pyc_page(cut, pages, [streams[b][0] for b in children], reads)
        check(key is not None, "missing negative control")
        p = pages[key]
        control = analysis.target(folder, result, branch, key, p, reads, set(), "pyc")
        check(ordinary(p) == "ordinary" and p.completed < p.initialized < cut.cut
              and key in repeated and control["both_file_block"], "old path was not rejected")
        pyc = p
        if not any(value[1] is p for value in targets.values()):
            targets["pyc"] = key, p

    delayed = {k: p for k, p in pages.items()
               if p.status(cut.end) == "dirty_pending" and p.state & w.DELAY}
    reasons = {k: exclusion(cut, k, p) for k, p in delayed.items() if p.size == PAGE}
    counts = Counter(reasons.values())
    selected = {k for k, v in reasons.items() if v == "observed"}
    check(cut.invalid.total() == cut.stats["invalidated_pages"], "invalidated denominator")
    versions = len(pages) + cut.invalid.total() + cut.stats["unknown_pages"] + cut.stats["unlinked_pages"]
    tables["history"].append(dict(
        branch=branch, versions=versions, rewrites=cut.stats["rewrites"], invalidated=cut.invalid.total(),
        invalid_no_bio=cut.invalid["no_bio_seen"], invalid_completed=cut.invalid["completed"],
        invalid_unknown=cut.invalid["unknown"], unknown=cut.stats["unknown_pages"],
        unlinked=cut.stats["unlinked_pages"], live=len(pages),
        before_scan=sum(p.verified_io and p.completed < cut.cut for p in pages.values()),
        io_unknown=sum(not p.verified_io for p in pages.values()),
        delayed=len(delayed), full=len(reasons),
        **{k: counts[k] for k in ("not_new", "frame_unconfirmed", "guest_busy", "order_unconfirmed")},
        observed=len(selected), observed_bytes=len(selected) * PAGE,
        first_full=sum(pages[k].first_bytes == PAGE for k in selected),
        requeues=sum(pages[k].retries for k in selected),
        samples=len(selected & matched.keys()), repeated=len(selected & repeated),
        ram_unknown=len(selected - matched.keys()) + len(selected & ambiguous)))
    dax_reads = {}
    for b, (m, data) in streams.items():
        parent = m["parent"]
        if not m["ops"] or (b not in children and parent not in children):
            continue
        lost = set() if b in children else retired(streams[parent], selected)
        seen = reads[b] if b in children else read_keys((m, data), pages, streams[parent])
        check(not lost & seen, "retired intermediate version counted again")
        demand = demand_offsets(m, data, captures[parent])
        dax = {k for k in seen & matched.keys() if matched[k] in demand}
        dax_reads[b] = dax
        tables["history_edges"].append(dict(
            origin=branch, parent=parent, reader=b, intermediate_freed=len(lost),
            intermediate_files=len({k[:2] for k in lost}), full_read=len(reasons.keys() & seen),
            observed_read=len(selected & seen), first_full_read=sum(
                pages[k].first_bytes == PAGE for k in selected & seen),
            observed_sampled=len(selected & seen & matched.keys()),
            unsampled_read=len((selected & seen) - matched.keys()), dax=len(selected & dax),
            dax_and_repeated=len(selected & dax & repeated)))
    if branch == "g0r2":
        common = set.intersection(selected, *dax_reads.values())
        tables["history_edges"].append(dict(origin=branch, reader="all", dax=len(common),
                                             dax_and_repeated=len(common & repeated)))
    for role, (k, p) in targets.items():
        live = pages.get(k) is p
        tables["history_first"].append(dict(
            branch=branch, role=role, add=p.added, first=p.first, first_bytes=p.first_bytes,
            last=p.version, census=p.census, allocated=p.allocated, pre_bio=p.bio,
            first_issue=p.first_issue, requeues=p.retries, issue=p.issue, completed=p.completed,
            initialized=p.initialized, verdict=ordinary(p), pyc_control=p is pyc, live=live,
            observed=live and k in selected, sampled=live and k in matched,
            repeated=live and k in repeated,
            dax_readers=" ".join(b for b, keys in dax_reads.items() if live and k in keys)))


def published(name, app):
    with (PUBLISHED / (name + ".csv")).open() as src:
        return [r for r in csv.DictReader(src) if r["app"] == app]


def application(batch, app, tables):
    folder = batch / "ownership" / app / "W"
    validated, streams = defaultdict(list), {}
    validate_cell(folder, validated)
    receipt, = published("receipts", app)
    check(receipt["sha256"] == validated["receipts"][0]["sha256"], "different W result")
    result = json.loads((folder / "result.json").read_bytes())
    captures = {e["branch_id"]: e["dax"]["capture"] for e in result["events"] if e["kind"] == "SNAPSHOT"}
    hashes = {r["branch"]: r["metadata_sha256"] for r in published("streams", app)}
    for wave in fragment(app, True)["waves"]:
        for path in wave["paths"]:
            b, parent = path["id"], path["parent"]
            start = streams[parent][0]["cut"] if parent else 0
            m, data, stream = archive(folder, path, result["events"], start)
            check(hashes[b] == stream["metadata_sha256"], "different W stream")
            streams[b] = m, data
    # Verify the negative control before reporting the opportunity.
    for branch in reversed(captures) if app == "django" else captures:
        meta, data = streams[branch]
        cut = Cut()
        pages = cut.replay(RECORD.iter_unpack(data), meta)
        previous = result["next_io"].get(meta["parent"])
        list(analysis.reconcile(cut, result["next_io"][branch], previous))
        summarize(folder, result, streams, captures, branch, cut, pages, tables)
        del pages, cut


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    tables = defaultdict(list)
    for app in ("django", "ruff"):
        application(args.batch, app, tables)
    args.output.mkdir(mode=0o700)
    for name, rows in tables.items():
        dump(args.output / (name + ".csv"), sorted(rows, key=lambda r: r.get("branch", r.get("origin"))))


if __name__ == "__main__":
    main()
