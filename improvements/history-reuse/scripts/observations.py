"""Read only previously validated seals. The returned page identities stay private."""
import csv
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from importlib import import_module
import json
from pathlib import Path

from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.probes.writers import WriterCut
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.source_ranges import offsets

prior = import_module("improvements.post-fork-sharing.scripts.opportunity")
measure = prior.measure
PROOFS = Path(prior.__file__).parents[1] / "results"


def read_csv(path):
    with path.open() as stream:
        return list(csv.DictReader(stream))


def receipt(batch, label):
    directory = PROOFS if batch == "content" else PROOFS / batch
    row, = [r for r in read_csv(directory / "receipts.csv") if r.get("graph_name", label) == label]
    return row


def decode_writer(args):
    """Check a single archive against the published stream receipt and its own capture."""
    folder, path, events, run_id, digest, proof, binding = args
    meta, data, observed = archive(folder, path, events, int(proof["start"]))
    check(all(str(v if v is not None else "") == proof[k] for k, v in observed.items())
          and meta["run_id"] == run_id and meta["graph"] == digest,
          "mixed writer streams")
    _, demand = prior.scan(meta, data, binding)
    labels = defaultdict(dict)
    if path["save"]:
        cut = WriterCut(meta)
        pages = cut.replay(RECORD.iter_unpack(data), meta)
        check(not cut.stats["rq_errors"], "failed writeback")
        replaced = {r[2:4] for r in RECORD.iter_unpack(memoryview(data)[:(meta["cut"]-meta["start"])*RECORD.size])
                    if r[-1] == ord("L") and r[4]}
        for (ino, gen, i), p in pages.items():
            if not (p.actor and not p.mixed and p.version < p.success and p.verified_io):
                continue
            f = ino, gen
            kind = ("replace" if f in replaced else "new") if f in cut.created else (
                "truncate" if cut.classes.get(f) == "truncated" else "existing")
            phase, _, writer, _ = prior.describe(p.actor)
            labels[f][i] = (p.sector // 8, kind, phase, writer)
    return path["id"], path["parent"], dict(labels), demand


def writers(folder, graph, result, roots):
    proofs = {r["branch"]: r for r in read_csv(PROOFS / "writers/streams.csv")}
    captures = {e["branch_id"]: e["dax"]["capture"] for e in result["events"] if e["kind"] == "SNAPSHOT"}
    tasks = []
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name, parent = path["id"], path["parent"]
            check(proofs[name]["start"] == (proofs[parent]["cut"] if parent else "0"), "bad lineage")
            binding = None
            if parent:
                old = roots[parent]
                base = measure.keys(roots[proofs[parent]["parent"]]) if proofs[parent]["parent"] else set()
                new, = measure.keys(old) - base
                binding, = [b for b in captures[parent]["bindings"]
                            if b["kind"] == 0 and tuple(b["identity"]) == new[:2]]
            events = [e for e in result["events"] if e["branch_id"] == name]
            tasks.append((folder, path, events, result["run_id"], graph["digest"], proofs[name], binding))
    labels, reads = {}, defaultdict(set)
    with ProcessPoolExecutor(max_workers=4) as pool:
        for name, parent, actors, demand in pool.map(decode_writer, tasks):
            if name in roots:
                labels[name] = actors
            if parent:
                reads[parent].update(demand)
    return labels, reads


@dataclass(slots=True)
class File:
    key: tuple
    size: int
    fid: bytes
    hashes: tuple
    blocks: tuple
    positions: tuple
    fresh: tuple
    tail: bytes

    def entries(self, fresh):
        indices = self.fresh if fresh else range(len(self.hashes))
        for i in indices:
            d = self.hashes[i]
            if d != measure.ZERO:
                yield self.blocks[i], d


def backing(trace, root):
    """Encode slot and page within this root only. A slot boundary cannot form a run."""
    result = {}

    def visitor(slot):
        def visit(lba, offset, count):
            # measure.mapped already validates 8 consecutive sectors per page.
            for i in range(-lba % 8, count, 8):
                result[(lba + i) // 8] = (slot << 54) + (offset + i) // 8
        return visit

    offsets(root, trace, visitors={i: visitor(i) for i, s in enumerate(root["sources"]) if s})
    return result


class Catalog:
    def __init__(self, trace, roots):
        self.trace, self.roots = trace, roots
        self.files = {}
        self.tails = {}

    def __call__(self, path, current, table, history, physical, layout):
        name = path["id"]
        root = self.roots[name]
        positions = backing(self.trace, root)
        slot, = [i for i, s in enumerate(root["sources"]) if s and (*s["identity"], s["generation"]) in current]
        check(all(positions[b] == (slot << 54) + n for b, n in physical.items()), "wrong source")
        tails = measure.verified(self.trace / (name + ".tails"), root["tails_sha256"])
        end = 0
        sizes = {}
        fresh_tails = tail_bytes = 0
        for ino, gen, size, spans in layout["files"]:
            n, rem = divmod(size, PAGE)
            tail = b""
            if rem:
                if n:
                    tail = tails[end:end+measure.WIDTH]
                    end += measure.WIDTH
                if any(a <= n < a+k and b+n-a in physical for a, k, b in spans):
                    fresh_tails += 1
                    tail_bytes += rem
            sizes[ino, gen] = size, tail
        check(end == len(tails) and len(sizes) == len(layout["files"]), "inconsistent file list")
        self.tails[name] = dict(tail_pages=fresh_tails, tail_bytes=tail_bytes)
        output = self.files[name] = []

        def visit(key, fid, pages, changed):
            size, tail = sizes[key]
            blocks = tuple(pages.get(i) for i in range(size // PAGE))
            ds = tuple(table.get(b, measure.ZERO) for b in blocks)
            pos = tuple(positions.get(b) for b in blocks)
            fresh = tuple(i for i, b in enumerate(blocks) if b in changed)
            output.append(File(key, size, fid, ds, blocks, pos, fresh, tail))
        return visit


def collect(directory, batch, label):
    folder = directory / "replay" / label / "C"
    trace = folder / "source-trace"
    ref = receipt(batch, label)
    waves = measure.verified(trace / "waves.jsonl", ref["trace_sha256"])
    roots = {k: r for wave in map(json.loads, waves.splitlines()) for k, r in wave["saved"].items()}
    graph = read_graph(GRAPHS / (label + ".json"))
    result = json.loads(measure.verified(folder / "result.json", ref["result_sha256"]))
    catalog = Catalog(trace, roots)
    observed = measure.run(directory, label, catalog)
    check(all(ref[k] == str(v) for k, v in observed["receipts"][0].items()), "different batch")
    for files in catalog.files.values():
        files.sort(key=lambda file: file.key)
    return catalog, observed["roots"], graph, result
