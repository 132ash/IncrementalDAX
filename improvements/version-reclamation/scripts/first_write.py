"""Reconcile Ruff BPO child page versions with parent radix leaves and native I/O."""
import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from hashlib import sha256
from importlib import import_module
from itertools import groupby
import json
from pathlib import Path

from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.probes.writeback import Page
from evaluation.checkpoint.report import check_path
from evaluation.checkpoint.run import fragment
from evaluation.workloads.runner.audit import check_policy, check_version
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump, metrics, verify_events
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.source_ranges import offsets
from evaluation.workloads.runner.vm.dax_evidence import validate_dax

edges = import_module("improvements.file-lifecycle.scripts.edges")
groups = import_module("improvements.file-lifecycle.scripts.grouping")


def mutations(directory, event):
    """Yield op and start/count in 512 B sectors, checking the entire sealed prefix."""
    io = event["dax"]["capture"]["native_io"]
    name = event["snapshot_id"]
    check(Path(name).name == name and io["discard_trace"] and not io["trace_errors"]
          and not io["discard_errors"], "missing or incomplete native trace")
    data = (directory / (name + ".discard")).read_bytes()
    check(sha256(data).hexdigest() == event["mutation_trace"]["discard"], "changed native trace")
    seen = Counter()
    for row in data.splitlines():
        op, first, count = row.decode("ascii").split(",")
        sector, length = int(first), int(count)
        check(op in ("D", "W", "A", "F") and (sector == length == 0 if op == "F" else
              0 <= sector and 0 < length <= 512), "invalid native mutation")
        seen[op] += 1
        seen[op + "_bytes"] += length * 512
        yield op, sector, length
    check((seen["D"], seen["D_bytes"], seen["W"] + seen["A"], seen["W_bytes"] + seen["A_bytes"],
           seen["A"], seen["F"], sum(seen[op] for op in "DWAF")) == tuple(io[k] for k in (
               "discards", "discard_bytes", "writes", "write_bytes", "fuas", "flushes", "trace_rows")),
          "native mutations and snapshot counters differ")


@dataclass(slots=True)
class History:
    writes: int = 0
    last_write: int = 0
    last_discard: int = 0
    before: str = "parent"
    partial: bool = False


def history(rows, image_bytes):
    """Writes may reorder with writes. The exclusive barriers order each D against all W/A."""
    blocks = defaultdict(History)
    for n, (op, sector, count) in enumerate(rows, 1):
        check((sector + count) * 512 <= image_bytes, "mutation past end of disk")
        if op == "F":
            continue
        for block in range(sector // 8, (sector + count + 7) // 8):
            h = blocks[block]
            if block * 8 < sector or (block + 1) * 8 > sector + count:
                h.partial = True
            if op == "D":
                h.last_discard = n
            else:
                if h.last_write or h.last_discard:
                    h.before = "private" if h.last_write > h.last_discard else "discard_zero"
                h.last_write = n
                h.writes += 1
    return dict(blocks)


def prior_kind(root, directory):
    """Classify all eight sectors, preserving explicit ZERO and unindexed holes."""
    kinds = bytearray(root["image_bytes"] // 512)
    labels = {bytes([i]) * 8: name for i, name in enumerate(("hole", "base", "incremental", "zero"))}

    def mark(start, n, code):
        kinds[start:start + n] = bytes([code]) * n

    visitors = {i: (lambda start, off, n, code=2 if i else 1: mark(start, n, code))
                for i, body in enumerate(root["sources"]) if body}
    offsets(root, directory, visitors=visitors, zero=lambda start, n: mark(start, n, 3))
    return lambda block: labels.get(bytes(kinds[block * 8:block * 8 + 8]), "mixed")


class FirstPage(Page):
    __slots__ = ("initial_bytes",)

    def write(self, seq, offset, count, pfn):
        if not self.version:
            self.initial_bytes = count
        super().write(seq, offset, count, pfn)


class FirstCut(edges.Lifetime):
    page_type = FirstPage


def previous(page, block, cut, guest, host):
    """Count one initial submission per current file page, never infer it from the final value."""
    if (not page.verified_io or page.prior_io or page.sector != page.mapping or page.sector != block * 8
            or not 0 < page.allocated < page.bio or cut.last_alloc.get(block) != page.allocated
            or cut.last_write.get(block) != page.completed):
        return "unknown"
    if host is None:
        return "untraced"
    events = guest[block]
    h = host.get(block)
    if (not h or h.partial or h.writes != len(events) or h.last_discard > h.last_write
            or not events or events[-1] != page.completed
            or len(events) > 1 and events[-2] >= page.allocated):
        return "unknown"
    return h.before


def first_writes(cut, pages, child, upper, lookup, host):
    guest = defaultdict(list)
    for seq, sector, size in cut.completions:
        for block in range(sector // 8, sector // 8 + size // PAGE):
            guest[block].append(seq)
    files = child.written(pages)
    counts = Counter()
    for key, page in pages.items():
        origin = cut.classes.get(key[:2], "existing")
        shape = "full" if page.initial_bytes == PAGE else "assembled" if page.size == PAGE else "partial"
        parent = before = "unknown"
        if key in files:
            block, _ = files[key]
            parent = lookup(block)
            if block in child.index and child.index[block][0][:2] == upper:
                before = previous(page, block, cut, guest, host)
        counts[origin, shape, parent, before] += 1
    return [dict(origin=o, first=s, parent=p, before=b, pages=n)
            for (o, s, p, b), n in sorted(counts.items())]


def policies(parent, heat):
    """Select at parent publication without access to the child or its release history."""
    blocks = set(parent.index)
    check(all(b in heat and not heat[b].partial and heat[b].last_write > heat[b].last_discard
              for b in blocks), "unaccounted parent block")
    lba = groups.partition(blocks, groups.runs(blocks))
    # Same number and size of groups. Ties prefer the newest completed write then the LBA.
    ranked = sorted(blocks, key=lambda b: (-heat[b].writes, -heat[b].last_write, b))
    hot = [set(ranked[i * groups.CAPACITY:i * groups.CAPACITY + len(part)]) for i, part in enumerate(lba)]
    # Adjacent LBAs written to adjacent body offsets need no guest file hints.
    # Split a contiguous LBA range at any append-order discontinuity.
    streams = []
    for span in groups.runs(blocks):
        streams.extend(list(run) for _, run in groupby(span, key=lambda b: parent.index[b][1] - b * PAGE))
    by_stream = groups.partition(blocks, sorted(streams, key=lambda s: (-len(s), s[0])))
    by_file = groups.partition(blocks, groups.file_runs(parent, blocks)[0])
    result = dict(lba=lba, heat=hot, stream=by_stream, file=by_file)
    check(all(list(map(len, parts)) == list(map(len, lba)) and set.union(*parts) == blocks
              for parts in result.values()), "different budgets")
    return result


def retained(choices, parent, child):
    """Child-only references. The parent still pins every group through final cleanup."""
    live = {b for b, ref in parent.index.items() if child.index.get(b) == ref}
    for policy, parts in choices.items():
        selected = set().union(*parts[:-1])
        remaining = [len(part & live) for part in parts]
        low = [(len(part) - n, n) for part, n in zip(parts, remaining) if 0 < 10 * n < 3 * len(part)]
        copied = sum(n for _, n in low) if sum(dead for dead, _ in low) >= groups.CAPACITY else 0
        print(policy, "different dedicated pages vs lba/heat/stream",
              *(len(selected - set().union(*choices[k][:-1])) for k in ("lba", "heat", "stream")),
              "live pages per group", remaining, "auto read pages", copied)


def report(batch, dest):
    folder = batch / "lifecycle/ruff/C"
    trace = folder / "source-trace"
    graph = fragment("ruff", True)
    raw = (folder / "result.json").read_bytes()
    run = json.loads(raw)
    m = metrics(run)
    check(m["graph"] == graph["digest"] and m["wait"] == "recorded" and not m["reclaim"]
          and m["arm"] == "C" and m["cap_gib"] == 30.5 and run["switches"]["count_writes"] == "Y",
          "wrong diagnostic")
    check_path(run["events"], graph)
    verify_events(graph, run)
    validate_audit(run, json.loads((folder / "ram-verified.json").read_bytes()))
    validate_dax(run["events"], run["backend"], fair=True)
    events = {e["branch_id"]: e for e in run["events"] if e["kind"] == "SNAPSHOT"}
    legacy = "native_io" not in events["trunk2"]["dax"]["capture"]
    manifest = (trace / "waves.jsonl").read_bytes()
    if legacy:
        check_policy(run, "C")
        previous_runs = Path(edges.__file__).parents[1] / "results/edges.csv"
        ref, = (r for r in csv.DictReader(previous_runs.read_text().splitlines()) if r["app"] == "ruff")
        check(sha256(raw).hexdigest() == ref["result_sha256"] and sha256(manifest).hexdigest() == ref["trace_sha256"],
              "unrecognized historical sample")
    else:
        check_version(run, "discard", True, batch)
    waves = list(map(json.loads, manifest.splitlines()))
    check([w["held"] for w in waves] == [["trunk1"], ["trunk1", "trunk2"], []], "wrong retained roots")
    layouts, roots = {}, {}
    for name, wave in zip(events, waves):
        root = roots[name] = wave["saved"][name]
        cap = events[name]["dax"]["capture"]
        check(wave["graph"] == graph["digest"] and cap["generation"] == root["generation"]
              and not cap["compaction"] and not cap["payload_copy_bytes"]
              and [(i, s["identity"], s["bytes"], root["source_sectors"][i] * 512)
                   for i, s in enumerate(root["sources"]) if s] ==
                  [(s["slot"], s["identity"], s["bytes"], s["live_bytes"]) for s in cap["sources"]],
              "wrong root or unexpected relocation in short fragment")
        layouts[name] = edges.Layout(trace, name, root)
    print("result", sha256(raw).hexdigest())
    parent, child = layouts["trunk1"], layouts["trunk2"]
    check(len(parent.sources) == 1 and roots["trunk1"]["image_bytes"] == roots["trunk2"]["image_bytes"],
          "unexpected initial source")
    host = None
    if not legacy:
        size = roots["trunk2"]["image_bytes"]
        choices = policies(parent, history(mutations(trace, events["trunk1"]), size))
        retained(choices, parent, child)
        host = history(mutations(trace, events["trunk2"]), size)
    start = json.loads((folder / "trunk1.json").read_bytes())["cut"]
    meta, data, _ = archive(folder, graph["waves"][1]["paths"][0], run["events"], start)
    print("device deltas", edges.device_stats(meta))
    cut = FirstCut()
    pages = cut.replay(RECORD.iter_unpack(data), meta)
    check(not cut.inflight and not any(cut.stats[k] for k in (
          "rq_errors", "unpaired", "direct_bytes", "shared_events", "H", "range_mismatches",
          "unmatched_bytes")), "ambiguous write path")
    upper = tuple(events["trunk2"]["dax"]["capture"]["previous_upper"]["data"]["identity"])
    rows = first_writes(cut, pages, child, upper, prior_kind(roots["trunk1"], trace), host)
    print("pages", sum(x["pages"] for x in rows), "unknown", sum(x["pages"] for x in rows if x["before"] == "unknown"))
    check(not dest.exists(), "output exists")
    dump(dest, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("dest", type=Path)
    report(**vars(parser.parse_args()))
