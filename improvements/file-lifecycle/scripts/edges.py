"""Reconcile C file versions, completed writes, ext4 allocation and sealed offsets."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.probes.records import archive, reread
from evaluation.checkpoint.probes.writeback import Cut
from evaluation.checkpoint.report import check_path
from evaluation.checkpoint.run import CAPS, LABELS, ORIGINAL, controls, fragment
from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump, metrics, verify_events
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.source_ranges import offsets
from evaluation.workloads.runner.vm.dax_evidence import validate_dax


class Layout:
    """Keep only unambiguous, aligned, complete incremental pages."""

    def __init__(self, trace, name, root):
        raw = (trace / (name + ".ext4")).read_bytes()
        check(sha256(raw).hexdigest() == root["ext4_sha256"], "changed ext4 observation")
        meta = json.loads(raw)
        self.count, self.per_group = meta["blocks"], meta["per_group"]
        self.groups = [bytes.fromhex(g) if g is not None else None for g in meta["groups"]]
        self.files = {(ino, gen): (size, extents) for ino, gen, size, extents in meta["files"]}
        self.sources = {i: (*s["identity"], s["generation"])
                        for i, s in enumerate(root["sources"]) if i and s}
        self.index = {}
        self.pending = None
        visitors = {slot: self.visitor(key) for slot, key in self.sources.items()}
        masks = offsets(root, trace, visitors=visitors)
        check(self.pending is None and sum(m.bit_count() for m in masks.values()) == 8 * len(self.index)
              == sum(root["source_sectors"][1:]), "split, partial or aliased pages")

    def visitor(self, key):
        def visit(lba, offset, count):
            if self.pending is not None:
                check(self.pending == (key, lba, offset), "split source page")
            else:
                check(lba % 8 == offset % 8 == 0, "unaligned source")
            for n in range(-lba % 8, count, 8):
                self.index[(lba + n) // 8] = key, (offset + n) * 512
            self.pending = (key, lba + count, offset + count) if (lba + count) % 8 else None
        return visit

    def allocated(self, block):
        check(0 <= block < self.count, "block outside ext4")
        group, pos = divmod(block, self.per_group)
        data = self.groups[group]
        if data is not None:
            return bool(data[pos // 8] & (1 << (pos % 8)))

    def written(self, pages):
        """Return file-page -> (physical block, full file page) for live application writes."""
        result = {}
        for f, (size, extents) in self.files.items():
            for start, count, block in extents:
                for i in range(min(count, max(0, (size + PAGE - 1) // PAGE - start))):
                    key = (*f, start + i)
                    if key not in pages:
                        continue
                    check(key not in result and self.allocated(block + i) is True,
                          "nonunique or unallocated live extent")
                    result[key] = (block + i, start + i < size // PAGE)
        return result


class Lifetime(Cut):
    """Retain invalidated page versions separately from the latest extent owner."""

    def __init__(self):
        super().__init__()
        self.invalid = defaultdict(list)
        self.freed, self.truncated, self.replaced = set(), set(), set()
        self.last_alloc, self.last_write = {}, {}
        self.pieces = Counter()

    def drop(self, f, reason):
        if reason == "invalidated" and f in self.files:
            self.invalid[f].extend(self.files[f].values())
        super().drop(f, reason)

    def event(self, seq, row, app):
        off, size, ino, gen, extra, tag = row
        kind, f = chr(tag), (ino, gen)
        if kind == "T":
            check(not off, "nonzero truncate needs range tracking")
            self.truncated.add(f)
        elif kind == "X":
            self.freed.add(f)
        elif kind == "L" and extra:
            self.replaced.add(f)
        elif kind == "M" and extra & 1:
            count = off & 0xffffffff
            check(0 < count <= 32768, "invalid allocation")
            for block in range(size // 8, size // 8 + count):
                self.last_alloc[block] = seq
        elif kind == "K" and size:
            check(off % 8 == 0 and size % PAGE == 0, "partial completion")
            for block in range(off // 8, off // 8 + size // PAGE):
                self.last_write[block] = seq
        elif kind == "w" and app:
            origin = self.classes.get(f, "existing")
            prior = "same_epoch" if off // PAGE in self.files.get(f, {}) else (
                "logical_zero" if origin != "existing" else "unknown")
            self.pieces[f, origin, prior, size == PAGE] += size
        super().event(seq, row, app)

    def temporary(self, layout, upper):
        """Classify only born + written + freed. No evidence of b is not proof of no I/O."""
        files = self.created & self.freed & self.success.keys()
        stats, seen = defaultdict(Counter), defaultdict(set)
        for f in files:
            for page in self.invalid[f]:
                label = temp_status(self, page, layout, upper) if f not in self.unknown else "unknown"
                stats[label]["versions"] += 1
                stats[label]["unique_bytes"] += page.size
                seen[label].add(f)
        return dict(temp_files=len(files), temp_bytes=sum(self.success[f] for f in files),
                    temp_versions=sum(v["versions"] for v in stats.values())), [
            dict(state=k, files=len(seen[k]), **stats[k]) for k in sorted(stats)]

    def writes(self):
        totals = Counter()
        for (f, origin, prior, full), size in self.pieces.items():
            totals[origin, prior, f in self.replaced, full] += size
        check(totals.total() == self.stats["write_bytes"] and not self.stats["range_mismatches"]
              and not self.stats["unmatched_bytes"], "write_end and write_iter differ")
        return [dict(origin=o, prior=p, replacement=r, full_page=full, bytes=n)
                for (o, p, r, full), n in sorted(totals.items())]


def temp_status(cut, page, layout, upper):
    if page.error or page.prior_io:
        return "unknown"
    if not page.bio:
        return "no_submit_observed"
    if not page.verified_io or page.mapping != page.sector or not 0 < page.allocated < page.bio:
        return "unknown"
    block = page.sector // 8
    if cut.last_alloc.get(block, 0) > page.completed or cut.last_write.get(block, 0) > page.completed:
        return "reallocated_or_rewritten"
    if layout.allocated(block) is not False or cut.last_write.get(block) != page.completed:
        return "unknown"
    if block not in layout.index:
        return "free_no_incremental"
    # An inherited mapping at the same LBA does not prove this version was sealed.
    return "free_indexed" if layout.index[block][0] == upper else "unknown"


def inherited(cut, old, new, previous):
    """Observe the same guest blocks in the child. No inference from inode death alone."""
    stats = Counter()
    sizes = Counter()
    for (ino, gen, _), (block, _) in previous.items():
        if (ino, gen) not in cut.truncated:
            continue
        sizes[ino, gen] += 1
        body = old.index.get(block)
        allocated = new.allocated(block)
        if body is None or allocated is None or block not in new.index:
            label = "unknown"
        else:
            label = ("retained" if new.index[block] == body else "parent_only")
            label += "_allocated" if allocated else "_free"
        stats[label] += 1
    return dict(files=len(sizes), pages=sizes.total(), top10_pages=sum(v for _, v in sizes.most_common(10)),
                **{k: stats[k] for k in ("retained_free", "retained_allocated",
                   "parent_only_free", "parent_only_allocated", "unknown")})


def demand_offsets(meta, data, capture):
    """Demand reads/faults only. Exclude speculative fault-around ranges."""
    bindings = {(s["binding"], s["generation"]): s for s in capture["bindings"]
                if not s["kind"] and s["slot"]}
    seen = set()
    for op in meta["ops"]:
        first, end = (op[k] - meta["start"] for k in ("start", "end"))
        for off, size, index, generation, kind, tag in RECORD.iter_unpack(
                memoryview(data)[first * RECORD.size:end * RECORD.size]):
            if tag != ord("D") or kind not in (1, 2):
                continue
            binding = bindings.get((index, generation))
            if binding:
                start = off - binding["offset"]
                check(0 <= start and start + size <= binding["length"]
                      and not (start | size) % PAGE, "out-of-binding DAX access")
                seen.update((*binding["identity"], x) for x in range(start, start + size, PAGE))
    return seen


def sharing(folder, views, layouts, live, streams, capture):
    raw = (folder / "siblings.json").read_bytes()
    check(sha256(raw).hexdigest() == views["pfn_sha256"] and views["audit"] == ORIGINAL
          and views["g2r0"] == views["g2r1"] != views["local"]
          and views["g2r0_pages"] == views["g2r1_pages"], "wrong restored version or PFN receipt")
    pairs = {(d, i, off): (l, r) for d, i, off, l, r in json.loads(raw)}
    parent = layouts["g1r2"]
    dax = set.intersection(*(demand_offsets(*streams[b], capture) for b in ("g2r0", "g2r1")))
    rows = []
    for name, versions in live.items():
        surviving = {}
        for key, (block, full) in versions.items():
            source = layouts[name].index.get(block)
            if source and source == parent.index.get(block):
                surviving[key] = (*source[0][:2], source[1]), full
        read = [reread(RECORD.iter_unpack(streams[b][1]), streams[b][0], surviving)
                for b in ("g2r0", "g2r1")]
        both = read[0] & read[1]
        for full in (True, False):
            keys = {k for k, (_, complete) in surviving.items() if full == complete}
            offsets = [surviving[k][0] for k in keys & both]
            found = [pairs.get(o, (None, None)) for o in offsets]
            same = {a for a, b in found if a and a == b}
            rows.append(dict(origin=name, full_page=full, inherited=len(keys),
                             left=len(keys & read[0]), right=len(keys & read[1]), both=len(found),
                             dax_both=sum(o in dax for o in offsets),
                             same=sum(a == b and bool(a) for a, b in found),
                             distinct=sum(bool(a and b and a != b) for a, b in found),
                             missing=sum(not (a and b) for a, b in found), shared_pfns=len(same),
                             union_pfns=len({p for pair in found for p in pair if p})))
    return rows


def device_stats(meta):
    first, last = meta["devices_start"], meta["devices_end"]
    check(first["host"]["diskseq"] == last["host"]["diskseq"]
          and first["guest"]["dev"] == last["guest"]["dev"]
          and first["guest"]["mounts"] == last["guest"]["mounts"] and first["guest"]["mounts"],
          "wrong root device")
    out = {}
    for key in ("guest", "host"):
        a, b = first[key], last[key]
        check(a["limit"] == b["limit"], "discard limit changed")
        out[key + "_limit"] = a["limit"]
        for label in ("discards", "sectors"):
            out[key + "_" + label] = b[label] - a[label]
    for label, x, y in zip(("detached", "copied"), first["guest"]["writes"],
                           last["guest"]["writes"], strict=True):
        out[label] = y - x
    check(min(out.values()) >= 0, "device counters reset")
    return out


def process(folder, app, tables):
    graph = fragment(app, True)
    raw = (folder / "result.json").read_bytes()
    result = json.loads(raw)
    m = metrics(result)
    flags = dict(controls(app, "C", False), count_writes="Y")
    check(result["source_trace"] and result["switches"] == flags and m["arm"] == "C"
          and m["wait"] == "recorded" and not m["reclaim"] and m["graph"] == graph["digest"]
          and m["cap_gib"] == CAPS[LABELS[app]] and result["confirmation"] == "same_host"
          and result["vm_writeback"]["dirty_background_bytes"] == 0, "wrong diagnostic")
    verify_events(graph, result)
    check_path(result["events"], graph)
    validate_audit(result, json.loads((folder / "ram-verified.json").read_bytes()))
    check_policy(result, "C")
    check(list(readbacks(result)), "missing guest readbacks")
    validate_dax(result["events"], result["backend"], fair=True)
    captures = {e["branch_id"]: e["dax"]["capture"] for e in result["events"] if e["kind"] == "SNAPSHOT"}
    trace = folder / "source-trace"
    manifest = (trace / "waves.jsonl").read_bytes()
    tables["edges"].append(dict(app=app, **m, result_sha256=sha256(raw).hexdigest(),
                                trace_sha256=sha256(manifest).hexdigest()))
    streams, layouts, live, held = {}, {}, {}, set()
    for wave, row in zip(graph["waves"], map(json.loads, manifest.splitlines()), strict=True):
        saves = {p["save"] for p in wave["paths"] if p["save"]}
        held = (held | saves) - set(wave["release"])
        check(row["graph"] == graph["digest"] and row["saved"].keys() == saves
              and sorted(held) == row["held"], "wrong wave or release")
        for path in wave["paths"]:
            name, parent = path["id"], path["parent"]
            start = streams[parent][0]["cut"] if parent else 0
            meta, data, info = archive(folder, path, result["events"], start)
            streams[name] = meta, data
            expected = {k: flags[k] for k in ("count_writes", "discard_handoff", "handoff_mode", "discard_sample")}
            for part in ("devices_start", "devices_end"):
                check(meta[part]["guest"]["flags"] == dict(expected, full_overwrite="Y"),
                      "unexpected guest flags")
            tables["devices"].append(dict(app=app, **info, **device_stats(meta)))
            if name not in saves:
                continue
            root, cap = row["saved"][name], captures[name]
            check(root["generation"] == cap["generation"] and cap["compaction"] is None
                  and cap["payload_copy_bytes"] == 0 and cap["handoff_enabled"]
                  and [(j, s["identity"], s["bytes"], root["source_sectors"][j] * 512)
                       for j, s in enumerate(root["sources"]) if s] ==
                      [(s["slot"], s["identity"], s["bytes"], s["live_bytes"]) for s in cap["sources"]],
                  "wrong source generation or unexpected relocation")
            layout = layouts[name] = Layout(trace, name, root)
            upper_id = tuple(cap["previous_upper"]["data"]["identity"])
            upper, = [s for s in layout.sources.values() if s[:2] == upper_id]
            cut = Lifetime()
            pages = cut.replay(RECORD.iter_unpack(data), meta)
            check(not cut.inflight and not any(cut.stats[k] for k in (
                "rq_errors", "unpaired", "direct_bytes", "shared_events", "H")), "ambiguous write path")
            major, minor = cut.markers["Z"][2]
            check(meta["devices_start"]["guest"]["dev"] == f"{major}:{minor}", "different filesystem")
            written = live[name] = layout.written(pages)
            confirmed = sum(pages[k].verified_io and pages[k].sector == b * 8
                            and b in layout.index and layout.index[b][0] == upper
                            for k, (b, _) in written.items())
            temp, groups = cut.temporary(layout, upper)
            free = sum(layout.allocated(b) is False for b in layout.index)
            unknown = sum(layout.allocated(b) is None for b in layout.index)
            base = dict(app=app, branch=name)
            tables["lifetime"].append(dict(**base, writes=cut.stats["writes"], bytes=cut.stats["write_bytes"],
                files=len(cut.success), released=len(cut.freed), renamed_over=len(cut.replaced),
                **temp, live_pages=len(pages), mapped=len(written), confirmed=confirmed,
                indexed=len(layout.index), free_indexed=free, allocation_unknown=unknown,
                block_write_bytes=sum(n for _, _, n in cut.completions),
                writeback_bytes=cap["freeze_end"] - cap["freeze_start"]))
            for table, rows in (("temporary", groups), ("writes", cut.writes())):
                tables[table].extend(dict(**base, **r) for r in rows)
            if parent:
                tables["truncate"].append(dict(**base, **inherited(cut, layouts[parent], layout, live[parent])))
                # File invalidation can leave the very same block mapping behind.
                # Do not count a read of its replacement as an ancestor reread.
                if app == "django":
                    ended = cut.truncated | cut.freed | cut.created
                    live[parent] = {k: v for k, v in live[parent].items()
                                    if k[:2] not in ended and k not in written}
            del pages, cut
    if app == "django":
        tables["sharing"].extend(sharing(folder, result["versions"], layouts, live, streams, captures["g1r2"]))
    return layouts, live


def report(django, ruff, dest):
    tables = defaultdict(list)
    for app, batch in (("django", django), ("ruff", ruff)):
        process(batch / "lifecycle" / app / "C", app, tables)
    check(len({row["build"] for row in tables["edges"]}) == 1, "mixed C builds")
    dest.mkdir(parents=True, exist_ok=False)
    for name, rows in tables.items():
        dump(dest / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("django", type=Path)
    parser.add_argument("ruff", type=Path)
    parser.add_argument("dest", type=Path)
    report(**vars(parser.parse_args()))
