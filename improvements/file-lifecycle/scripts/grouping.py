"""Compare layouts frozen at first publication. No mutation of a root or its files."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import groupby

from evaluation.checkpoint.probes.stream import PAGE
from evaluation.workloads.runner.events import check

# Use the existing reclaim-byte budget as the capacity of each of the three
# dedicated bodies. One residual body holds every other page including metadata.
CAPACITY = (32 << 20) // PAGE
POLICIES = ("original", "lba", "file")


def runs(blocks):
    """Descending contiguous LBA ranges, tied by guest address."""
    spans = []
    for _, entries in groupby(enumerate(sorted(blocks)), key=lambda x: x[1] - x[0]):
        span = [b for _, b in entries]
        spans.append(span)
    return sorted(spans, key=lambda span: (-len(span), span[0]))


def partition(blocks, candidates, capacity=CAPACITY):
    """Choose one prefix per large range, then fill missing groups by LBA."""
    count = min(3, (len(blocks) - 1) // capacity)
    remaining = set(blocks)
    parts = []
    for span in candidates:
        if len(parts) == count:
            break
        if len(span) >= capacity:
            part = set(span[:capacity])
            check(len(part) == capacity and part <= remaining, "overlapping candidate")
            parts.append(part)
            remaining -= part
    if len(parts) < count:
        tail = sorted(remaining)
        for i in range(count - len(parts)):
            part = set(tail[i * capacity:(i + 1) * capacity])
            parts.append(part)
            remaining -= part
    return parts + [remaining]


def file_runs(layout, blocks):
    """Only written extents present at this cut. Merge adjacent logical file pages."""
    spans, seen = [], set()
    for f, (size, extents) in layout.files.items():
        previous = -2
        for first, length, start in extents:
            for i in range(min(length, (size + PAGE - 1) // PAGE - first)):
                b = start + i
                if b not in blocks:
                    continue
                check(b not in seen and layout.allocated(b) is True, "ambiguous file extent")
                seen.add(b)
                if first + i != previous + 1:
                    pages = []
                    spans.append((f, first + i, pages))
                pages.append(b)
                previous = first + i
    spans.sort(key=lambda row: (-len(row[2]), row[0], row[1]))
    return [row[2] for row in spans], seen


@dataclass
class Body:
    born: int
    offsets: dict
    regular: set
    large: set
    groups: dict

    @classmethod
    def publish(cls, wave, layout, pages):
        # Decide the block control before consulting any file boundary.
        blocks = set(pages)
        control = partition(blocks, runs(blocks))
        spans, regular = file_runs(layout, blocks)
        candidate = partition(blocks, spans)
        check(list(map(len, control)) == list(map(len, candidate)), "different capacity")
        large = {b for span in spans if len(span) >= CAPACITY for b in span}
        return cls(wave, pages, regular, large, dict(original=[blocks], lba=control, file=candidate))


def classify(layout):
    groups = defaultdict(dict)
    for b, (source, off) in layout.index.items():
        groups[source][b] = off
    return groups


def join(layouts, bodies, wave):
    """Join by immutable identity and byte offset, checking the guest LBA has not moved."""
    per_root, live, shared, used, unknown = {}, defaultdict(set), defaultdict(set), defaultdict(set), defaultdict(set)
    for name, layout in layouts.items():
        per_root[name] = {}
        for key, pages in classify(layout).items():
            if key not in bodies:
                bodies[key] = Body.publish(wave, layout, pages)
            else:
                check(pages.items() <= bodies[key].offsets.items(), "moving or new sealed reference")
            per_root[name][key] = set(pages)
            shared[key].update(live[key].intersection(pages))
            live[key].update(pages)
            for b in pages:
                allocated = layout.allocated(b)
                if allocated is None:
                    unknown[key].add(b)
                elif allocated:
                    used[key].add(b)
    counts = Counter(dict.fromkeys(("indexed", "shared", "mixed_dead", "file_dead", "large_run_dead",
                                    "free_indexed", "free_file", "free_ancestor", "unknown",
                                    "retained_elsewhere"), 0))
    free_indexed = {}
    for key, mask in live.items():
        body = bodies[key]
        dead = body.offsets.keys() - mask
        free = free_indexed[key] = mask - used[key] - unknown[key]
        partial = set().union(*(mask - r[key] for r in per_root.values() if key in r))
        counts.update(indexed=len(mask), shared=len(shared[key]), mixed_dead=len(dead),
                      file_dead=len(dead & body.regular), large_run_dead=len(dead & body.large),
                      free_indexed=len(free), free_file=len(free & body.regular),
                      free_ancestor=len(free) if body.born < wave else 0,
                      unknown=len(unknown[key]), retained_elsewhere=len(partial))
    return per_root, live, shared, counts, free_indexed


def compare(bodies, per_root, live, shared, policy, free):
    """Estimate exits from mixed sources and potential split of shared pages.

    Recompute the low-liveness decision per root, never against the union.
    Only charge the pages still referenced by the compacting root.
    """
    retired = mixed_read = mixed_count = largest = moved = split = triggers = bound = 0
    for key, mask in live.items():
        for group in bodies[key].groups[policy]:
            referenced = mask & group
            remain = len(referenced)
            # An upper bound only. The block contract does not authorize this.
            if referenced and referenced <= free[key]:
                bound += len(group)
            if not remain:
                retired += len(group)
            elif remain != len(group):
                mixed_count += 1
                mixed_read += remain
    for root in per_root.values():
        slots, low = 1, []
        for key, mask in root.items():
            for group in bodies[key].groups[policy]:
                remain = mask & group
                if not remain:
                    continue
                slots += 1
                if len(remain) * 10 < len(group) * 3:
                    low.append((len(group) - len(remain), len(remain), len(remain & shared[key])))
        largest = max(largest, slots)
        check(slots < 24, "model reached the automatic slot threshold")
        if sum(n for n, _, _ in low) >= CAPACITY:
            triggers += 1
            moved += sum(n for _, n, _ in low)
            split += sum(n for _, _, n in low)
    return dict(policy=policy, max_slots=largest, whole_exit=retired, extra_exit_bound=bound, mixed_groups=mixed_count,
                mixed_read=mixed_read, auto_roots=triggers, auto_copy=moved, auto_shared=split)
