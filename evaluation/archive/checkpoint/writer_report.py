"""Ruff saved-sibling attribution. Keep identifiers, page hashes and frames private."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from evaluation.checkpoint.probes.records import archive, reread
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.probes.writers import WriterCut, stable_frame
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.archive.checkpoint import content_report as measure

LABEL = "ruff-patr-long"
UNKNOWN = ("unknown", "", "unknown", "unknown")


class Snapshot:
    """Occurrence identity is local to one root. The digest is the unit of accounting."""

    def __init__(self):
        self.files = {}
        self.pages = {}
        self.old = set()
        self.whole_old = set()
        self.inherited = set()
        self.indexed = set()
        self.free_only = set()
        self.allocated = set()
        self.novel = set()
        self.read = set()
        self.dax = set()
        self.before_save = set()
        self.after_io = set()
        self.frames = {}
        self.completed = set()
        self.survived = set()
        self.actors = {}

    def classify(self, peer):
        shared = self.novel & peer.novel
        whole = {(d, self.files[k[:2]]) for k, (d, _, _) in self.pages.items() if d in shared}
        matches = {d for k, (d, _, _) in peer.pages.items() if (d, peer.files[k[:2]]) in whole}
        return dict(A=self.old, B=matches, C=shared - matches, D=self.novel - shared)


class Contents:
    def __init__(self, pairs):
        self.saved = {name: Snapshot() for name in pairs}
        self.file_ids = defaultdict(set)

    def __call__(self, path, current, table, history, physical, layout):
        name = path["id"]
        snap = self.saved.get(name)
        if snap:
            source, = current
            snap.source = source[:2]
            # Do not assume that an old occurrence is free to reuse after
            # parent release. Track only sources still mapped by this root.
            candidates = {table[b] for b in physical if table[b] in history and table[b] != measure.ZERO}
            allocation = measure.allocation(layout)
            indexed, allocated, unknown = set(), set(), set()
            for b, d in table.items():
                if b not in physical and d in candidates:
                    indexed.add(d)
                    state = allocation(b)
                    if state:
                        allocated.add(d)
                    elif state is None:
                        unknown.add(d)
        parent_files = self.file_ids[path["parent"]]

        def visit(f, file_id, pages, changed):
            self.file_ids[name].add(file_id)
            if not snap:
                return
            snap.files[f] = file_id
            for index, block in pages.items():
                digest = table.get(block, measure.ZERO)
                if digest == measure.ZERO:
                    continue
                if block not in changed:
                    snap.inherited.add(digest)
                    continue
                snap.pages[(*f, index)] = digest, block, physical[block]
                if digest in history:
                    snap.old.add(digest)
                    # Only a newly written nonzero full file page can enter A.
                    # The upper also contains metadata, freed blocks and tails.
                    if digest in indexed:
                        snap.indexed.add(digest)
                        if digest in allocated:
                            snap.allocated.add(digest)
                        elif digest not in unknown:
                            snap.free_only.add(digest)
                    if file_id in parent_files:
                        snap.whole_old.add(digest)
                else:
                    snap.novel.add(digest)
        return visit


def describe(actor):
    """Fixed public categories. Never publish arbitrary task or file names."""
    phase, index, comm, _, suffix = actor
    role = {b"rustc": "rustc", b"ld": "ld", b"cargo": "cargo", b"git": "git"}.get(comm, "other")
    if role == "ld":
        artifact = "link"
    else:
        artifact = next((kind for ext, kind in (
            (b"part.bin", "part.bin"), (b"ache.bin", "cache-suffix"), (b"ucts.bin", "products-suffix"),
            (b".bin", "other-bin"), (b".rmeta", "rmeta"), (b".o", "object"),
            (b".rlib", "rlib"), (b".a", "archive")) if suffix.endswith(ext)), "other")
    return phase, index, role, artifact


def attribute(snap, pages, sample, sweeps):
    """Give a digest one vote. Retain ambiguity across all of its occurrences."""
    for key, (digest, block, _) in snap.pages.items():
        page = pages.get(key)
        known = (page and page.actor and not page.mixed and page.version < page.success
                 and page.verified_io and page.sector == block * 8)
        actor = describe(page.actor) if known else UNKNOWN
        if snap.actors.setdefault(digest, actor) != actor:
            snap.actors[digest] = UNKNOWN
        if not known:
            continue
        if page.read > page.success:
            snap.before_save.add(digest)
            if page.read > page.completed:
                snap.after_io.add(digest)
        if (not sweeps or page.success > sample["start"] or page.size != PAGE or
                (page.removed and page.removed <= sample["end"])):
            continue
        frame = stable_frame(sweeps, page.pfn)
        if frame is not None:
            # Use one stable physical representative per content, preferring
            # a completed write. This never charges a local duplicate twice.
            if digest not in snap.frames or page.completed <= sample["start"]:
                snap.frames[digest] = frame
            if page.completed <= sample["start"]:
                snap.completed.add(digest)
                # CF_VALID from the pre-sync census. This is guest cache
                # continuity, not a second host PFN observation at freeze.
                if (page.census > sample["end"] and page.state & (1 << 8)
                        and (not page.removed or page.removed > page.census)):
                    snap.survived.add(digest)


def samples(folder, pair, events, frontier):
    """A/B/A/B order inside the original score-to-snapshot interval."""
    bound = min(e["start_ns"] for e in events if e["branch_id"] in pair and e["kind"] == "SNAPSHOT")
    start = max(e["end_ns"] for e in events if e["branch_id"] in frontier and e["kind"] == "SCORE")
    sweeps = {}
    cursor = start
    for i in range(2):
        for branch in pair:
            meta = json.loads((folder / (branch + ".json")).read_bytes())
            sample = meta["sample"]
            check(meta["ops"][-1]["end"] <= sample["start"] <= sample["end"] <= meta["before_save"],
                  "sample crosses a command or snapshot")
            obs = sample["rounds"][i]
            check(cursor <= obs["start_ns"] < obs["end_ns"] <= bound, "late or unordered sample")
            cursor = obs["end_ns"]
            data = measure.verified(folder / f"{branch}.pm{i}", obs["sha256"])
            check(len(data) == 8 * (8 << 30) // PAGE, "wrong pagemap size")
            sweeps.setdefault(branch, []).append(data)
    return sweeps, bound - start


def scan(meta, data, binding):
    """Count actual write_iter bytes even in unsaved paths. Collect only demand DAX."""
    totals = Counter()
    demand = set()
    for op in meta["ops"]:
        lo, hi = [(op[k] - meta["start"]) * RECORD.size for k in ("start", "end")]
        previous = None
        for off, size, slot, gen, extra, tag in RECORD.iter_unpack(memoryview(data)[lo:hi]):
            check((previous == ord("@")) == (tag == ord("W")), "unpaired writer event")
            previous = tag
            if tag == ord("W"):
                totals[op["kind"]] += size
            if (binding and tag == ord("D") and extra in (1, 2)
                    and (slot, gen) == (binding["binding"], binding["generation"])):
                rel = off - binding["offset"]
                check(0 <= rel and rel + size <= binding["length"] and size > 0
                      and (rel | size) % PAGE == 0, "out-of-source access")
                demand.update(range(rel // PAGE, (rel + size) // PAGE))
        check(previous != ord("@"), "split command")
    return totals, demand


def observe(folder, graph, result, saved, pairs):
    events = result["events"]
    captures = {e["branch_id"]: e["dax"]["capture"] for e in events if e["kind"] == "SNAPSHOT"}
    cursors, proofs, modules = {None: 0}, [], set()
    for i, wave in enumerate(graph["waves"]):
        if i in pairs:
            frontier = {p["id"] for p in wave["paths"]}
            sweeps, interval = samples(folder, pairs[i], events, frontier)
        for path in wave["paths"]:
            branch, parent = path["id"], path["parent"]
            meta, data, proof = archive(folder, path, events, cursors[parent])
            check(meta["graph"] == graph["digest"] and meta["run_id"] == result["run_id"],
                  "wrong replay for guest archive")
            modules.add(meta["module_sha256"])
            cursors[branch] = meta["cut"]
            snap = saved.get(parent)
            binding = None
            if snap:
                binding, = [s for s in captures[parent]["bindings"] if s["kind"] == 0
                            and tuple(s["identity"]) == snap.source]
            totals, demand = scan(meta, data, binding)
            proof.update(wave=i, decision=path.get("decision"), saved=int(bool(path["save"])),
                         **{k.lower() + "_bytes": totals[k] for k in ("TOOL", "SCORE", "ARTIFACT", "VERIFY")})
            if snap:
                seen = reread(RECORD.iter_unpack(data), meta, snap.pages, writers=True)
                touched = {snap.pages[key][0] for key in seen}
                # DAX fault handlers can satisfy demand without filemap_fault
                # returning VM_FAULT_LOCKED. Count a bound source only once.
                direct = {digest for digest, _, pos in snap.pages.values() if pos in demand}
                snap.read.update(touched)
                snap.read.update(direct)
                snap.dax.update(direct)
                proof.update(parent_contents_read=len(touched | direct), parent_dax=len(direct),
                             parent_file_and_dax=len(touched & direct))
            if branch in saved:
                cut = WriterCut(meta)
                pages = cut.replay(RECORD.iter_unpack(data), meta)
                check(not cut.stats["rq_errors"], "failed root write")
                attribute(saved[branch], pages, meta["sample"], sweeps[branch])
                lo = (meta["sample"]["end"] - meta["start"]) * RECORD.size
                hi = (meta["cut"] - meta["start"]) * RECORD.size
                tags = Counter(r[-1] for r in RECORD.iter_unpack(memoryview(data)[lo:hi]))
                proof.update(range_mismatches=cut.stats["range_mismatches"],
                             unpaired_requests=cut.stats["unpaired"], score_to_save_ns=interval,
                             cache_deletions=tags[ord("-")], census_rows=tags[ord("C")])
                del pages, cut
            proofs.append(proof)
            del data
    check(len(modules) == 1, "changed writer probe")
    return proofs


def report(saved, comparisons, roots):
    profiles, windows = [], []
    for row in comparisons:
        pair = row["branches"].split()
        left, right = (saved[k] for k in pair)
        groups = left.classify(right)
        for name, snap, peer in ((pair[0], left, right), (pair[1], right, left)):
            classes = groups if snap is left else snap.classify(peer)
            root, = [r for r in roots if r["branch"] == name]
            check(classes["B"] == groups["B"] and classes["C"] == groups["C"]
                  and len(classes["A"]) == root["old"] and len(classes["B"]) == row["whole"]
                  and len(classes["C"]) == row["partial"]
                  and len(snap.actors) == sum(map(len, classes.values())) == root["nonzero"] - root["local"],
                  "classification disagrees with saved-root accounting")
            for kind, contents in classes.items():
                by_writer = defaultdict(set)
                for d in contents:
                    by_writer[snap.actors[d]].add(d)
                for actor, ds in sorted(by_writer.items()):
                    profiles.append(dict(wave=row["wave"], branch=name, category=kind, phase=actor[0],
                        op=actor[1], writer=actor[2], artifact=actor[3], pages=len(ds),
                        parent_file=len(ds & snap.whole_old), inherited_file=len(ds & snap.inherited),
                        inherited_index=len(ds & snap.indexed), free_only=len(ds & snap.free_only),
                        allocated=len(ds & snap.allocated),
                        reread_before_save=len(ds & snap.before_save), read_after_io=len(ds & snap.after_io),
                        resident=len(ds & snap.frames.keys()),
                        resident_completed=len(ds & snap.completed), successor_read=len(ds & snap.read),
                        successor_dax=len(ds & snap.dax)))
        # Repeated A is already charged to the ancestor. It is useful for
        # comparing two children once that ancestor stops being a live root.
        for kind, ds in (("A", left.old & right.old), ("B", groups["B"]), ("C", groups["C"])):
            both = {d for d in ds & left.frames.keys() & right.frames.keys()
                    if left.frames[d] != right.frames[d]}
            done = both & left.completed & right.completed
            part = {d for d in ds if all(s.actors[d][2:] == ("rustc", "part.bin") for s in (left, right))}
            score = {d for d in ds if left.actors[d][0] == right.actors[d][0] == "SCORE"}
            windows.append(dict(wave=row["wave"], branches=row["branches"], category=kind,
                copies=len(ds), score_both=len(score), part_bin_both=len(part), resident_both=len(both),
                resident_one_completed=len(both & (left.completed | right.completed)),
                resident_both_completed=len(done), completed_part_bin=len(done & part),
                continued_to_census=len(done & left.survived & right.survived),
                before_read_both=len(ds & left.before_save & right.before_save),
                after_io_read_both=len(ds & left.after_io & right.after_io),
                successor_read_either=len(ds & (left.read | right.read)),
                successor_read_both=len(ds & left.read & right.read),
                successor_dax_both=len(ds & left.dax & right.dax)))
    return profiles, windows


def run(batch):
    folder = batch / "replay" / LABEL / "C"
    graph = read_graph(GRAPHS / f"{LABEL}.json")
    pairs = {}
    for i, wave in enumerate(graph["waves"]):
        paths = [p for p in wave["paths"] if p["save"]]
        if len(paths) == 2 and paths[0]["parent"] and paths[0]["parent"] == paths[1]["parent"]:
            pairs[i] = [p["id"] for p in paths]
    check(pairs, "no saved sibling pair")
    detail = Contents(name for names in pairs.values() for name in names)
    tables = measure.run(batch, LABEL, detail)
    for snap in detail.saved.values():
        check(snap.inherited & snap.old <= snap.allocated <= snap.indexed <= snap.old,
              "inconsistent old content and allocation")
    result = json.loads(measure.verified(folder / "result.json", tables["receipts"][0]["result_sha256"]))
    check([r["wave"] for r in tables["comparisons"]] == list(pairs), "unexpected comparison group")
    tables["streams"] = observe(folder, graph, result, detail.saved, pairs)
    tables["attribution"], tables["windows"] = report(detail.saved, tables["comparisons"], tables["roots"])
    return tables


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(exist_ok=False)
    for table, rows in run(args.batch).items():
        dump(args.output / (table + ".csv"), rows)
