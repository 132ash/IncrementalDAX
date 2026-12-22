"""Reconcile Ruff writers and replay bounded searches on independent branches samples."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from . import matches, observations as obs
from .aliases import aliases
from .prefix import Trials
from .timeline import Timeline

LABEL = "ruff-patr-long"
ARCHIVE = Path(__file__).resolve().parents[1] / "archive"
METHODS = dict(file_w="early", file_b="file", block_b="block", block_Q="request",
               file_b_cached="hot_file", block_b_cached="hot_block")


def stream(folder, path, graph, result, proofs):
    name, parent = path["id"], path["parent"]
    ref = proofs[name]
    check(ref["start"] == proofs[parent]["cut"], "different inherited cursor")
    meta, raw, observed = archive(folder, path, result["events"], int(ref["start"]))
    check(meta["run_id"] == result["run_id"] and meta["graph"] == graph["digest"]
          and all(str(v if v is not None else "") == ref[k] for k, v in observed.items()),
          "different archived stream")
    return meta, raw


def unsaved(raw):
    """No census, no freeze and no final LBA or content inference."""
    c = Counter()
    positions = set()
    for off, size, ino, gen, extra, tag in RECORD.iter_unpack(raw):
        k = chr(tag)
        if k == "b":
            c["b"] += 1
            positions.add((ino, gen, off))
        if k in "QJK":
            check(not extra and off % 8 == size % PAGE == 0, "partial or failed block I/O")
            c[k] += size // PAGE
    return dict(b=c["b"], first=len(positions), later=c["b"]-len(positions),
                Q_pages=c["Q"], J_pages=c["J"], K_pages=c["K"],
                balance=c["Q"]-c["J"]-c["K"])


def timing(cut, sampled, old):
    for first in (True, False):
        items = [s for s in cut.submissions if s.first == first]
        full = [s for s in items if s.full]
        result = dict(
            ordinal="first" if first else "later", b=len(items),
            no_w=sum(not s.version for s in items),
            partial=sum(bool(s.version and not s.full) for s in items),
            full=len(full), one=sum(s.start == s.full for s in full),
            assembled=sum(s.start < s.full for s in full),
            modified=sum(s.full < s.version for s in full),
            lost=sum(s.lost and bool(s.version) for s in items),
            W_before=sum(bool(s.success) for s in items),
            new_unwritten=sum(0 < s.version < s.allocated and s.attrs & 3 == 3 for s in items),
            prior_map=sum(0 < s.allocated < s.version for s in items),
            no_new_map=sum(not s.allocated for s in items),
            full_before_M=sum(s.full < s.allocated < s.bio for s in full),
            conversion=sum(s.flags & 1 for s in items), converted=sum(bool(s.converted) for s in items),
            completed=sum(s.io() for s in items), retried=sum(bool(s.retries) for s in items),
            repeated_lba=sum(s.repeat_lba for s in items), ended=sum(bool(s.ended) for s in items),
            mapped=sum(s.mapped() for s in items))
        if sampled:
            nonzero = [s for s in items if s.digest and s.digest != matches.ZERO]
            possible = [s for s in nonzero if s.digest in old]
            result.update(valid_b=sum(bool(s.digest) for s in items), nonzero=len(nonzero),
                          unique=len({s.digest for s in nonzero}), anywhere=len(possible),
                          unique_anywhere=len({s.digest for s in possible}),
                          same_w=sum(s.same_write for s in possible),
                          hint_before_b=sum(bool(s.hint) for s in possible),
                          hint_before_M=sum(0 < s.hint < s.allocated for s in possible))
        yield dict(**result, byte_verified=None, referenced=None)


def sealed(cut, files, old, sampled):
    """Only this step may see the child seal. A surviving version needs an unbroken chain."""
    stats, unique = Counter(), defaultdict(set)
    traced = set()
    for f in files:
        for i in f.fresh:
            d = f.hashes[i]
            if d == matches.ZERO:
                continue
            hit = d in old
            key = (*f.key, i)
            stats["pages"] += 1
            unique["pages"].add(d)
            if hit:
                stats["anywhere"] += 1
                unique["anywhere"].add(d)
            p = cut.files.get(f.key, {}).get(i)
            s = cut.latest.get(key)
            if (not p or not s or f.key in cut.unknown or f.key in cut.pending or
                    not p.verified_io or s.ended or s.reused or s.lost or not s.mapped()
                    or p.version != s.version or p.bio != s.bio or p.success <= p.version
                    or not cut.inodes.get(f.key, (0, 0))[1]):
                stats["untraced"] += 1
                stats["untraced_hit"] += hit
                continue
            check(s.sector == f.blocks[i] * 8 and p.initialized == s.converted, "wrong final extent")
            if sampled:
                check(s.digest == d and s.same_write, "different frozen bytes")
            traced.add(s.bio)
            stats["traced"] += 1
            stats["traced_hit"] += hit
            if hit:
                unique["traced_hit"].add(d)
                stats["first_hit" if s.first else "later_hit"] += 1
                stats["first_full_hit"] += s.first and bool(s.full)
                stats["first_full_fresh_lba"] += s.first and bool(s.full) and not s.repeat_lba
    fields = ("pages anywhere traced traced_hit untraced untraced_hit first_hit later_hit "
              "first_full_hit first_full_fresh_lba").split()
    check(len(traced) == stats["traced"] and stats["traced_hit"] + stats["untraced_hit"]
          == stats["anywhere"], "seal balance")
    return dict(**{k: stats[k] for k in fields}, **{
        "unique_" + k: len(unique[k]) for k in ("pages", "anywhere", "traced_hit")}), traced


def compare(cut, trials, old, traced):
    targets = [s for s in cut.submissions if s.digest in old]
    for mode, row in trials.results().items():
        attr = METHODS[mode]
        reasons = Counter(getattr(s, attr) for s in targets)
        hits = [s for s in targets if getattr(s, attr) == "hit"]
        strict = [s for s in hits if s.first and s.mapped() and s.full and s.same_write
                  and s.success and not s.lost and not s.repeat_lba and s.key[:2] not in cut.unknown]
        check(reasons.keys() <= {"none", "miss", "hit", "skip"} and
              len(hits) == sum(getattr(s, attr) == "hit" for s in cut.submissions),
              "unexplained candidate")
        yield dict(mode=mode, **row, b=len(cut.submissions), possible=len(targets),
                   no_choice=reasons["none"], wrong=reasons["miss"], unavailable=reasons["skip"],
                   hits=len(hits), also_file_b=sum(s.file == "hit" for s in hits),
                   also_block_b=sum(s.block == "hit" for s in hits),
                   unique_hits=len({s.digest for s in hits}), first=sum(s.first for s in hits),
                   strict=len(strict), sealed=sum(s.bio in traced for s in strict),
                   early_strict=sum(0 < s.hint < s.allocated for s in strict) if mode == "file_w" else None,
                   fallback=len(cut.submissions)-len(hits), compare_bytes=2*PAGE*len(hits),
                   host_hits=None, saved_bytes=None)


def check_blocks(catalog, name, parent, completed):
    """Independently compare the guest completions to the entire new source."""
    root = catalog.roots[name]
    source, = obs.measure.keys(root) - obs.measure.keys(catalog.roots[parent])
    slot, = [i for i, s in enumerate(root["sources"])
             if s and (*s["identity"], s["generation"]) == source]
    blocks = set()

    def visit(lba, offset, count):
        blocks.update(range(lba + (-lba % 8), lba + count, 8))

    obs.offsets(root, catalog.trace, visitors={slot: visit})
    check(completed == blocks, "guest completions vs new source")


def examples(cut, files, old, traced, parent):
    """Emit ring cursors only. Select the first complete hit and actual reversals."""
    originals = {f.key: f for f in parent}
    frozen = {(*f.key, i): f.hashes[i] for f in files for i in matches.query(f)}
    items = cut.submissions
    positive = next(s for s in items if s.bio in traced and s.first and s.full
                    and frozen[s.key] in old and s.success)
    by_key = defaultdict(list)
    for s in items:
        by_key[s.key].append(s)
    reset = next(s for s in items if s.first and s.ended and s.full and len(by_key[s.key]) > 1
                 and frozen.get(s.key) in old)
    rewrite = next(s for s in items if s.first and s.ended and not s.full
                   and len(by_key[s.key]) > 1 and frozen.get(s.key) in old)
    selected = [("first", positive), ("reset", reset), ("rewrite", rewrite)]
    if cut.trials:
        early = next(s for s in items if s.bio in traced and s.first and s.full
                     and 0 < s.hint < s.allocated and not s.repeat_lba)
        selected.append(("early", early))
    for case, sample in selected:
        for s in by_key[sample.key]:
            f, i = s.key[:2], s.key[-1]
            old_file = originals.get(f)
            same = bool(old_file and i < len(old_file.hashes) and old_file.hashes[i] == frozen[s.key])
            yield dict(case=case, start=s.start, full=s.full, last_w=s.version, W=s.success,
                       hint=s.hint if cut.trials else None,
                       M=s.allocated, b=s.bio, first_Q=s.first_issue, retries=s.retries, Q=s.issue,
                       K=s.completed, M4=s.converted, ended=s.ended, traced=int(s.bio in traced),
                       seal_same_offset=int(same), b_same_parent_lba=int(bool(
                           same and old_file.blocks[i] * 8 == s.sector)))


def run(inputs, batch):
    catalog, roots, graph, result = obs.collect(inputs / batch, batch, LABEL)
    folder = inputs / batch / "replay" / LABEL / "C"
    proofs = {r["branch"]: r for r in obs.read_csv(obs.PROOFS / batch / "streams.csv")
              if r.get("graph_name", LABEL) == LABEL}
    refs = {r["branch"]: r for r in obs.read_csv(ARCHIVE / "roots.csv") if r["batch"] == "writers"}
    budgets = {r["branch"]: int(r["manifest_bytes"]) for r in obs.read_csv(ARCHIVE / "selectors.csv")
               if (r["batch"], r["mode"], r["rate"], r["limit"]) == ("writers", "sample", "64", "1")}
    tables = defaultdict(list)
    sampled = batch == "branches"
    for wave in (2, 3):
        for path in graph["waves"][wave]["paths"]:
            name, parent = path["id"], path["parent"]
            if not path["save"] and sampled:
                continue
            meta, raw = stream(folder, path, graph, result, proofs)
            base = dict(batch=batch, parent=parent, branch=name)
            if not path["save"]:
                tables["pruned"].append(dict(**base, **unsaved(raw)))
                continue
            files = catalog.files[parent]
            old = {d for f in files for _, d in f.entries(False)}
            trials = Trials(files, budgets[name]) if sampled else None
            cut = Timeline(meta, trials)
            if sampled:
                cut.consume(raw, meta["cut"])
                check(list(cut.markers) == list("SEZ") and cut.markers["Z"][0] == meta["cut"]
                      and meta["before_save"] < cut.markers["S"][0]
                      and len({v[2] for v in cut.markers.values()}) == 1, "incomplete frozen prefix")
                cut.unknown.update(cut.pending)
                cut.unknown.update(f for f in cut.written.keys() | cut.success.keys()
                                   if cut.written[f] != cut.success[f])
            else:
                cut.replay(RECORD.iter_unpack(raw), meta)
            io = cut.validate()
            check_blocks(catalog, name, parent, cut.written_blocks)
            ref, = [r for r in roots if r["branch"] == name]
            check(io["distinct_lba"] == ref["mapped"], "write count vs seal")
            tables["traffic"].append(dict(**base, **io))
            tables["timeline"].extend(dict(**base, **r) for r in timing(cut, sampled, old))
            stats, traced = sealed(cut, catalog.files[name], old, sampled)
            check(stats["pages"] == ref["nonzero"], "different file page count")
            tables["seals"].append(dict(**base, **stats))
            if sampled:
                tables["budget"].extend(dict(**base, **r) for r in compare(cut, trials, old, traced))
            else:
                check(all(str(v) == refs[name][k] for k, v in stats.items() if k in refs[name]),
                      "writers totals changed")
                a = aliases(catalog, parent, name)
                check(a["anywhere"] == stats["anywhere"], "wrong alias denominator")
                tables["aliases"].append(dict(**base, **a))
            if name == "g2r0":
                tables["examples"].extend(dict(**base, **r) for r in
                    examples(cut, catalog.files[name], old, traced, files))
            del cut, raw, old, trials
    return tables


def main(inputs, output):
    output.mkdir(exist_ok=False)
    tables = defaultdict(list)
    with ProcessPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run, inputs, batch) for batch in ("writers", "branches")]
        for job in jobs:
            for name, rows in job.result().items():
                tables[name].extend(rows)
    for name, rows in tables.items():
        dump(output / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    main(args.inputs, args.output)
