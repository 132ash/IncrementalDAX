"""Join the Django truncate/rewrite episodes to parent files, I/O and frozen children."""
import argparse
from collections import defaultdict
from importlib import import_module
import json
from pathlib import Path

from evaluation.checkpoint.probes.branches import BranchCut
from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.stream import PAGE
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from . import observations as obs

branches = import_module("improvements.post-fork-sharing.scripts.branches")
LABEL = "django-patr"


class Rewrites(BranchCut):
    """Keep absolute sequence numbers, including the guest's digest and writer prefixes."""

    def __init__(self, meta):
        super().__init__(meta)
        self.log = defaultdict(list)

    def event(self, seq, row, app):
        super().event(seq, row, app)
        off, size, ino, gen, extra, tag = row
        if chr(tag) in "RVTWw+-UNXHLP":
            self.log[ino, gen].append((seq, chr(tag), off, size, extra))


def episode(log, ops, old_size):
    """One positive full read, invalidation and truncate, then a single buffered write."""
    changes = [(seq, kind) for seq, kind, *_ in log if kind in "VTWNXHLP"]
    check([k for _, k in changes] == ["V", "T", "W"], "ambiguous file lifetime")
    invalidate, truncate, success = [seq for seq, _ in changes]
    op, = [op for op in ops if op["start"] < invalidate and success <= op["end"]]
    reads = [seq for seq, kind, off, size, flags in log if op["start"] < seq < invalidate
             and kind == "R" and not off and size == old_size and not flags]
    check(op["kind"] == "TOOL" and len(reads) == 1, "missing same-tool read of parent")
    adds, writes = {}, set()
    for seq, kind, off, size, extra in log:
        if kind == "T":
            check(not off, "nonzero truncate")
        if kind == "w":
            index, pos = divmod(off, PAGE)
            check(truncate < seq < success and not pos and index not in writes,
                  "unrelated or repeated write_end")
            writes.add(index)
        if truncate < seq < success and kind in "+-U":
            check(kind == "+" and size == 1 and off not in adds, "ambiguous cache page")
            adds[off] = seq, extra
        if kind == "W":
            check(not off and not extra, "non-buffered or nonzero write")
            length = size
    check(writes == adds.keys(), "unmatched cache additions")
    return dict(tool=op["index"], read=reads[0], invalidated=invalidate, truncate=truncate,
                write_return=success, new_bytes=length), adds


def verify_pages(cut, key, op, adds):
    pages = cut.files[key]
    size = op["new_bytes"]
    check(branches.good_file(cut, key) and cut.lengths[key] == size and
          set(adds) == set(pages) == set(range((size + PAGE - 1) // PAGE)),
          "missing file generation or partial rewrite")
    for i, p in pages.items():
        add, frame = adds[i]
        check(frame == p.pfn and add < p.version < p.success == op["write_return"]
              and p.actor and not p.mixed and p.actor[:2] == ("TOOL", op["tool"])
              and p.valid == p.size == p.last_bytes == min(PAGE, size - i * PAGE)
              and p.digest and p.links and not p.prior_io, "write and cache page disagree")
        check(branches.completed(p) and p.success < p.allocated < p.bio and p.attrs == 7
              and p.conversion == 1 and p.initialized > p.completed, "unconfirmed allocation or I/O")
    return pages


def tail_blocks(catalog, branch):
    """The common catalog keeps the valid tail hash but omits its disk address."""
    path = catalog.trace / (branch + ".ext4")
    layout = json.loads(obs.measure.verified(path, catalog.roots[branch]["ext4_sha256"]))
    allocated = obs.measure.allocation(layout)
    tails = {}
    for ino, gen, size, spans in layout["files"]:
        n, rem = divmod(size, PAGE)
        if rem:
            for start, count, block in spans:
                if start <= n < start + count:
                    b = block + n - start
                    check(allocated(b) and (ino, gen) not in tails, "bad tail extent")
                    tails[ino, gen] = b
    return tails


def summarize(parent, child, key, cut, meta, files, tails, readers):
    old = files[parent][key]
    op, adds = episode(cut.log[key], meta["ops"], old.size)
    pages = verify_pages(cut, key, op, adds)
    full = op["new_bytes"] // PAGE
    common = min(full, len(old.hashes))
    check(old.tail and op["new_bytes"] % PAGE and all(p is not None for p in old.positions)
          and obs.measure.ZERO not in old.hashes and all(pages[i].digest != obs.measure.ZERO
                                                       for i in range(full)), "unexpected layout")
    same = {i for i in range(common) if old.hashes[i] == pages[i].digest}
    elsewhere = {i for i in range(full) if i not in same and pages[i].digest in old.hashes}
    old_blocks = (*old.blocks, tails[parent][key])
    moved = {i for i, b in enumerate(old_blocks) if i in pages and pages[i].sector != b * 8}
    sealed = any_dax = all_dax = None
    if meta["cut"]:
        new = files[child][key]
        blocks = (*new.blocks, tails[child][key])
        check(cut.inodes[key][0] == new.size == op["new_bytes"] and len(new.fresh) == full
              and branches.complete_file(pages, new.size) == new.fid
              and all(pages[i].sector == 8 * b and pages[i].initialized < pages[i].census
                      < meta["cut"] for i, b in enumerate(blocks)), "wrong frozen version")
        sealed = len(same)
        if readers:
            # Readers only qualify an already chosen page. Never use them to locate it.
            hits = [{i for i in same if new.positions[i] in demand} for demand in readers]
            any_dax, all_dax = len(set.union(*hits)), len(set.intersection(*hits))
    base = sum(pos >> 54 == 0 for pos in old.positions)
    check(base + len(old.fresh) == len(old.hashes), "unexpected older incremental source")
    return dict(parent=parent, branch=child, **op, old_bytes=old.size,
                old_base_full=base, old_parent_fresh_full=len(old.fresh),
                old_tail_bytes=old.size % PAGE, new_tail_bytes=op["new_bytes"] % PAGE,
                first_add=adds[0][0], first_write_end=pages[0].version,
                first_alloc=min(p.allocated for p in pages.values()),
                last_completion=max(p.completed for p in pages.values()), freeze=meta["cut"],
                cache_adds=len(adds), io_pages=len(pages), moved_including_tail=len(moved),
                full=full, same=len(same), different=common-len(same), no_old_full=full-common,
                elsewhere=len(elsewhere), unique_same=len({pages[i].digest for i in same}),
                prefix_same=next((i for i in range(full) if i not in same), full),
                moved_same=len(same & moved), sealed_same=sealed,
                same_local_reread=sum(pages[i].read > pages[i].initialized for i in same),
                successors=len(readers), same_dax_any=any_dax, same_dax_all=all_dax)


def run(batch):
    catalog, _, graph, result = obs.collect(batch, "branches", LABEL)
    files = {b: {f.key: f for f in fs} for b, fs in catalog.files.items()}
    tails = {b: tail_blocks(catalog, b) for b in files}
    folder = catalog.trace.parent
    proofs = {r["branch"]: r for r in obs.read_csv(obs.PROOFS / "branches/streams.csv")
              if r["graph_name"] == LABEL}
    captures = {e["branch_id"]: e["dax"]["capture"] for e in result["events"] if e["kind"] == "SNAPSHOT"}
    cursors, readers, edits = {None: 0}, defaultdict(list), []
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name, parent = path["id"], path["parent"]
            meta, data, proof = archive(folder, path, result["events"], cursors[parent])
            check(proof["metadata_sha256"] == proofs[name]["metadata_sha256"]
                  and meta["run_id"] == result["run_id"] and meta["graph"] == graph["digest"],
                  "mixed streams")
            cursors[name] = meta["cut"]
            if not parent:
                continue
            seen = set()
            for binding in captures[parent]["bindings"]:
                slot = binding["slot"]
                if binding["kind"] or not slot:
                    continue
                source = catalog.roots[parent]["sources"][slot]
                check(source["identity"] == binding["identity"], "wrong source binding")
                _, demand = obs.prior.scan(meta, data, binding)
                seen.update((slot << 54) + i for i in demand)
            readers[parent].append(seen)
            cut = Rewrites(meta)
            cut.consume(data, meta["cut"] or meta["retire"])
            keys = [f for f in cut.success if f not in cut.created and cut.classes.get(f) == "truncated"]
            check(sum(cut.success[f] for f in keys) == cut.stats["truncated_write_bytes"]
                  and not cut.stats["rq_errors"], "unaccounted truncated write or I/O failure")
            edits.extend((parent, name, key, cut, meta) for key in keys)
    return [summarize(*args, files, tails, readers[args[1]]) for args in edits]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows = run(args.batch)
    args.output.mkdir(mode=0o700)
    dump(args.output / "rewrite.csv", rows)
