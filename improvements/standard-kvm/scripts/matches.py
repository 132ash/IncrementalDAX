"""Compare a newly sealed file against observable files of its direct parent only."""
from collections import Counter, defaultdict
from itertools import groupby

from evaluation.workloads.runner.events import check
from .observations import PAGE, measure
from .segments import ENTRY, FANOUT, greedy, sampled

ZERO = measure.ZERO
RANGE = 16
MASK = (1 << 54) - 1


def query(file):
    return [i for i in file.fresh if file.hashes[i] != ZERO]


def same(file, indices, old):
    return {i for i in indices if i < len(old.hashes) and old.hashes[i] == file.hashes[i]}


def consecutive(file, old, indices):
    """File offsets, both LBAs and both source offsets must each advance by one."""
    def key(t):
        j, i = t
        return (i-j, file.blocks[i]-j, old.blocks[i]-j, file.positions[i]-j, old.positions[i]-j)
    return [sum(1 for _ in run) for _, run in groupby(enumerate(sorted(indices)), key)]


class Oracle:
    """Unbounded full index. Never supplied to candidate selection."""

    def __init__(self, files):
        self.files = files
        self.locations = defaultdict(list)
        self.whole = {}
        self.lba = {}
        for n, f in enumerate(files):
            self.whole.setdefault(f.fid, n)
            for i, d in enumerate(f.hashes):
                if d != ZERO:
                    self.locations[d].append((n, i))
                    self.lba[f.blocks[i]] = d

    def compare(self, f, indices):
        hits, aligned, votes = set(), set(), Counter()
        for i in indices:
            loc = self.locations.get(f.hashes[i])
            if loc:
                hits.add(i)
                for n, j in loc:
                    if i == j:
                        aligned.add(i)
                        votes[n] += 1
        exact = f.fid in self.whole
        winner = self.whole.get(f.fid)
        if winner is None and votes:
            winner = min(votes, key=lambda n: (-votes[n], n))
        old = self.files[winner] if winner is not None else None
        best = same(f, indices, old) if old else set()
        check(len(best) == max(votes.values(), default=0) and best <= aligned <= hits and
              (not exact or len(best) == len(indices)), "inconsistent file matches")
        return exact, old, best, aligned, hits


def bounds(parent, children, actors=None, reads=None):
    """Report occurrences. Empty parent means no observation, not a zero hit rate."""
    oracle = Oracle(parent) if parent is not None else None
    counts, profiles, opt = Counter(), defaultdict(Counter), {}
    unique = defaultdict(set)
    for f in children:
        indices = query(f)
        if not indices:
            continue
        counts["files"] += 1
        if oracle:
            exact, old, best, aligned, hits = oracle.compare(f, indices)
            opt[f.key] = len(best)
            runs = consecutive(f, old, best)
            counts.update(whole_files=int(exact), best_files=bool(best), any_files=bool(hits),
                          runs=len(runs), long_pages=sum(n for n in runs if n >= RANGE))
            # Describe similarity on the full logical file, not just the new mappings.
            coverage = 0
            if old:
                coverage = PAGE * sum(a == b for a, b in zip(f.hashes, old.hashes))
                if f.size == old.size and f.tail == old.tail:
                    coverage += f.size % PAGE
            if not exact and coverage * 5 >= 4 * f.size:
                counts.update(near_files=1, near_pages=len(best))
        for i in indices:
            d, b = f.hashes[i], f.blocks[i]
            unique["pages"].add(d)
            flags = {"pages": 1}
            if oracle:
                flags.update(same_lba=oracle.lba.get(b) == d, whole=exact, best=i in best,
                             aligned=i in aligned, anywhere=i in hits)
                flags["best_base"] = i in best and old.positions[i] >> 54 == 0
                flags["same_inode"] = i in best and old.key == f.key
                for field in ("whole", "best", "anywhere"):
                    if flags[field]:
                        unique[field].add(d)
            if actors is not None:
                actor = actors.get(f.key, {}).get(i)
                label = actor[1:] if actor and actor[0] == b else ("unknown",)*3
                seen = (f.positions[i] & MASK) in reads
                flags["dax"] = seen
                if oracle:
                    for field in ("whole", "best", "anywhere"):
                        flags[field + "_dax"] = seen and flags[field]
                profiles[label].update(flags)
            counts.update(flags)

    fields = ["files", "pages"]
    if oracle:
        fields += ("same_lba whole_files whole near_files near_pages best_files best aligned "
                   "any_files anywhere best_base same_inode runs long_pages").split()
    if actors is not None:
        fields += ["dax"] + (["whole_dax", "best_dax", "anywhere_dax"] if oracle else [])
    stats = {k: int(counts[k]) for k in fields}
    for field in ("pages", "whole", "best", "anywhere"):
        if field in fields:
            stats["unique_" + field] = len(unique[field])
    return stats, [dict(kind=k, phase=p, writer=w, **{x: int(y) for x, y in c.items()})
                   for (k, p, w), c in sorted(profiles.items())], opt


def keys(f, mode, rate, indices):
    if mode == "whole":
        yield f.fid
    elif mode == "prefix":
        for i in indices:
            if i >= rate:
                break
            yield i, f.hashes[i]
    else:
        for i in indices:
            if sampled(f.hashes[i], rate):
                yield f.hashes[i]


def index(files, mode, rate):
    postings = defaultdict(list)
    for n, f in enumerate(files):
        indices = (i for i, d in enumerate(f.hashes) if d != ZERO)
        for key in keys(f, mode, rate, indices):
            if mode == "whole":  # one representative per known whole file
                if key not in postings:
                    postings[key].append(n)
            elif len(postings[key]) <= FANOUT:
                postings[key].append(n)
    valid = {k: v for k, v in postings.items() if len(v) <= FANOUT}
    return valid, len(postings) - len(valid)


def select(f, indices, postings, mode, rate, limit, stats):
    """Prefix stops at first unique same-offset key. Sample votes use distinct digests."""
    votes = defaultdict(set)
    seen = set()
    for key in keys(f, mode, rate, indices):
        if key in seen:
            continue
        seen.add(key)
        stats["lookups"] += 1
        candidates = postings.get(key, ())
        if mode != "sample":
            if len(candidates) == 1:
                return candidates
            stats["ambiguous"] += bool(candidates)
        else:
            for n in candidates:
                votes[n].add(key)
    stats["empty"] += not seen
    chosen, ties = greedy(votes, limit)
    stats["ties"] += ties
    return chosen


def checks(f, old, indices, matches, stats):
    """Simulate range equality from 16 leaf digests. Charge failed descents too."""
    stats["file_checks"] += 1
    if f.fid == old.fid:
        return
    leaves = sum(i < len(old.hashes) for i in indices)
    for start in range(0, min(len(f.hashes), len(old.hashes))-RANGE+1, RANGE):
        stop = start + RANGE
        if not any(i in indices for i in range(start, stop)):
            continue
        stats["range_checks"] += 1
        if f.hashes[start:stop] == old.hashes[start:stop]:
            stats["range_pass"] += 1
            leaves -= sum(i in matches for i in range(start, stop))
    stats["leaf_checks"] += leaves


def manifest_size(f):
    return ENTRY * (1 + len(f.hashes) + bool(f.tail) + len(f.hashes) // RANGE)


def trial(parent, children, opt, postings, mode, rate, limit):
    stats, unique, loaded = Counter(), set(), set()
    for f in children:
        indices = query(f)
        if not indices:
            continue
        candidates = select(f, indices, postings, mode, rate, limit, stats)
        stats["queries"] += 1
        if not candidates:
            stats["none"] += 1
            stats["miss_none"] += opt[f.key]
            continue
        winner, best, union, all_hashes = None, set(), set(), set()
        positions = set(indices)
        for n in candidates:
            old = parent[n]
            loaded.add(n)
            rows = len(old.hashes)
            stats.update(manifests=1, manifest_pages=rows, manifest_bytes=manifest_size(old))
            matches = same(f, indices, old)
            checks(f, old, positions, matches, stats)
            stats["unused"] += matches <= union
            union.update(matches)
            all_hashes.update(old.hashes)
            if len(matches) > len(best):
                winner, best = old, matches
        runs = consecutive(f, winner, best)
        check(len(best) <= opt[f.key], "selector exceeded aligned oracle")
        stats.update(zero_hit=not best, suboptimal=len(best) < opt[f.key],
                     miss_choice=opt[f.key]-len(best), hits=len(best), union=len(union),
                     anywhere=sum(f.hashes[i] in all_hashes for i in indices),
                     runs=len(runs), long_pages=sum(n for n in runs if n >= RANGE))
        unique.update(f.hashes[i] for i in best)
    fields = ("queries lookups empty ambiguous ties none zero_hit suboptimal miss_none miss_choice "
              "manifests unused manifest_pages manifest_bytes file_checks range_checks range_pass "
              "leaf_checks hits union anywhere runs long_pages").split()
    check(stats["hits"] + stats["miss_none"] + stats["miss_choice"] == sum(opt.values()), "lost files")
    return dict(**{k: stats[k] for k in fields}, distinct_manifests=len(loaded),
                distinct_bytes=sum(manifest_size(parent[n]) for n in loaded),
                unique_hits=len(unique), verify_bytes=2 * PAGE * stats["hits"])


def selectors(parent, children, opt):
    for mode, rates in (("whole", (0,)), ("prefix", (1, 4, 16)), ("sample", (64, 16))):
        for rate in rates:
            postings, dropped = index(parent, mode, rate)
            entries = sum(map(len, postings.values()))
            for limit in ((1, 4) if mode == "sample" else (1,)):
                yield dict(mode=mode, rate=rate, limit=limit, index_entries=entries,
                           index_bytes=entries*ENTRY, dropped_keys=dropped,
                           **trial(parent, children, opt, postings, mode, rate, limit))
