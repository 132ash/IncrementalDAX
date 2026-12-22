"""Post-seal alias bounds for a hypothetical change to all parent matches."""
from collections import Counter, defaultdict

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.source_ranges import offsets
from .matches import MASK


def aliases(catalog, parent, name):
    """Use a verified Catalog. Count logical hits and distinct target offsets separately."""
    hits = Counter(d for f in catalog.files[name] for _, d in f.entries(True))
    root = catalog.roots[name]

    def sources(root):
        return {i: (*s["identity"], s["generation"]) for i, s in enumerate(root["sources"]) if s}

    old = sources(catalog.roots[parent])
    choices = defaultdict(set)
    for f in catalog.files[parent]:
        for digest, position in zip(f.hashes, f.positions, strict=True):
            if digest in hits:
                choices[digest].add((old[position >> 54], position & MASK))

    # Include base, freed ext4 blocks and all other mappings in this child's
    # actual radix tree. Slots are root-local. Count all eight sectors even
    # when a page straddles two radix runs.
    wanted = {key for group in choices.values() for key in group}
    check(len(wanted) == sum(map(len, choices.values())), "conflicting source digests")
    live = Counter()

    def visitor(identity):
        def visit(lba, start, count):
            end = start + count
            for page in range(start // 8, (end + 7) // 8):
                key = identity, page
                if key in wanted:
                    live[key] += min(end, page * 8 + 8) - max(start, page * 8)
        return visit

    offsets(root, catalog.trace, visitors={i: visitor(s) for i, s in sources(root).items()})
    check(all(n == 8 for n in live.values()), "expected unaliased complete C pages")
    total = forced = min_extra = max_extra = 0
    for digest, targets in choices.items():
        n = hits[digest]
        unused = sum(key not in live for key in targets)
        total += n
        forced += n if unused == 0 else 0
        min_extra += unused == len(targets)
        max_extra += min(n, unused)
    return dict(anywhere=total, unique_anywhere=len(choices), offsets=len(wanted),
                retained=len(live), all_retained_hits=forced, min_new_offsets=min_extra,
                max_new_offsets=max_extra, min_aliases=total - max_extra)
