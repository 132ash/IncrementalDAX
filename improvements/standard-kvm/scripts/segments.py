"""Compare sparse retrieval with identical page sets, samples and segment budgets."""
from collections import Counter, defaultdict
from itertools import groupby

from evaluation.checkpoint.probes.stream import PAGE
from evaluation.workloads.runner.events import check

SIZE = 256
ENTRY = 32 + 8  # SHA-256 and one sequence position (index) or LBA (manifest)
FANOUT = 32


def sampled(digest, rate):
    return int.from_bytes(digest[:8], "big") % rate == 0


def sparse_index(parent, rate):
    # Cap by occurrences, before coalescing votes per segment. Otherwise a change
    # of order alone could change which keys or how many entries fit in memory.
    postings = defaultdict(list)
    for pos, (_, digest) in enumerate(parent):
        if sampled(digest, rate) and len(postings[digest]) <= FANOUT:
            postings[digest].append(pos)
    index = {d: v for d, v in postings.items() if len(v) <= FANOUT}
    return index, len(postings) - len(index)


def greedy(votes, limit):
    """Consume the per-candidate sample sets, breaking ties by manifest order."""
    chosen, ties = [], 0
    while len(chosen) < limit:
        top = max(map(len, votes.values()), default=0)
        if not top:
            break
        leaders = [i for i, samples in votes.items() if len(samples) == top]
        ties += len(leaders) > 1
        winner = min(leaders)
        chosen.append(winner)
        covered = votes.pop(winner)
        for samples in votes.values():
            samples.difference_update(covered)
    return chosen, ties


def choose(keys, index, count, limit, near, width=SIZE):
    """The selector has no access to complete manifests or the match oracle."""
    votes = defaultdict(set)
    for key in keys:
        for pos in index.get(key, ()):
            votes[pos // width].add(key)
    chosen, ties = greedy(votes, limit)
    seeds = len(chosen)
    if near:
        for i in chosen[:seeds]:
            for j in (i + 1, i - 1):
                if 0 <= j < count and j not in chosen and len(chosen) < limit:
                    chosen.append(j)
    return chosen, seeds, ties


def long_ranges(pairs):
    """Both guest LBAs increase by one. This says nothing about source offsets."""
    runs = groupby(enumerate(sorted(pairs)), lambda t: (t[1][0] - t[0], t[1][1] - t[0]))
    return sum(n for _, run in runs if (n := sum(1 for _ in run)) >= 16)


def trial(parent, child, index, order, rate, limit, budget=None, width=SIZE):
    count = (len(parent) + width - 1) // width
    stats, winners, contents = Counter(), [], set()
    requests = []
    for start in range(0, len(child), width):
        query = child[start:start + width]
        keys = {d for _, d in query if sampled(d, rate)}
        chosen, seeds, ties = choose(keys, index, count, limit, order == "lba_near", width)
        stats.update(queries=1, empty=int(not keys), lookups=len(keys), ties=ties)
        requests.append((query, chosen, seeds, {d for _, d in query}, {}))
    # Give every query a first choice before any second choice. A limited
    # budget goes to votes before neighbors. This uses no page-level outcomes.
    for neighbor in (False, True):
        for rank in range(limit):
            for _, chosen, seeds, wanted, found in requests:
                if rank >= len(chosen) or (rank >= seeds) != neighbor:
                    continue
                length = width if budget is None else min(width, budget - stats["entries"])
                if not length:
                    break
                start = chosen[rank] * width
                pages = parent[start:start + length]
                before = len(found)
                for lba, d in pages:
                    if d in wanted:
                        found.setdefault(d, lba)
                stats.update(entries=len(pages), unused=int(len(found) == before),
                             manifests=1, neighbors=int(neighbor))
    for query, _, _, _, found in requests:
        stats["unserved"] += not found
        contents.update(found)
        winners.extend((lba, found[d]) for lba, d in query if d in found)
    return dict(queries=stats["queries"], empty=stats["empty"], lookups=stats["lookups"],
                ties=stats["ties"], unserved=stats["unserved"], manifests=stats["manifests"],
                neighbors=stats["neighbors"], unused=stats["unused"], checks=stats["entries"],
                manifest_bytes=stats["entries"] * ENTRY, hits=len(winners), unique_hits=len(contents),
                long_pages=long_ranges(winners), old_blocks=len({b for _, b in winners}),
                verify_bytes=2 * PAGE * len(winners))


def budgeted_lba(parent, child, rate, pages, width=SIZE):
    """Cap the total number of parent manifest entries, including partial final reads."""
    check(pages >= 0, "negative manifest budget")
    parent, child = sorted(parent), sorted(child)
    index, _ = sparse_index(parent, rate)
    entries = sum(map(len, index.values()))
    return dict(index_entries=entries, index_bytes=entries * ENTRY,
                **trial(parent, child, index, "lba_near", rate, 4, pages, width))


def compare(parent, child):
    """Inputs are nonzero full file pages in file order, one (4 KiB LBA, digest) per page."""
    for pages in (parent, child):
        check(len({b for b, _ in pages}) == len(pages), "a guest block has multiple owners")
    old = {d for _, d in parent}
    possible = sum(d in old for _, d in child)
    for order in ("file", "lba", "lba_near"):
        if order == "lba":
            parent, child = sorted(parent), sorted(child)
        for rate in (64, 16):
            index, dropped = sparse_index(parent, rate)
            entries = sum(map(len, index.values()))
            for limit in (1, 4):
                result = trial(parent, child, index, order, rate, limit)
                check(result["hits"] <= possible and result["manifests"] <= result["queries"] * limit,
                      "invalid coverage or budget")
                yield dict(order=order, rate=rate, limit=limit, pages=len(child), possible=possible,
                           index_entries=entries, index_bytes=entries * ENTRY, dropped_keys=dropped, **result)
