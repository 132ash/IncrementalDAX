"""Audit compacted versions against the parent index, native operations and new root."""
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import re

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.source_ranges import offsets
from .first_write import mutations

HEADER = "logical_sector,old_slot,old_sector,new_slot,new_sector,sectors,reused"
PAGE = 4096


def verified(directory, name, digest):
    check(Path(name).name == name, "invalid trace name")
    data = (directory / name).read_bytes()
    check(sha256(data).hexdigest() == digest, "changed relocation trace")
    return data


def key(source):
    return (*source["identity"], source["generation"])


class View:
    """Keep coalesced sector runs. A ZERO pointer is distinct from an absent entry."""
    def __init__(self, root, directory):
        self.root = root
        self.sources = {i: s for i, s in enumerate(root["sources"]) if s}
        self.runs = []

        def visitor(slot):
            def visit(first, sector, length):
                if self.runs:
                    start, end, old, offset = self.runs[-1]
                    if first == end and old == slot and (slot == -1 or offset + end - start == sector):
                        self.runs[-1] = (start, first + length, slot, offset)
                        return
                self.runs.append((first, first + length, slot, sector))
            return visit

        zero = visitor(-1)
        offsets(root, directory, visitors={i: visitor(i) for i in self.sources if i},
                zero=lambda first, length: zero(first, 0, length))
        self.starts = [r[0] for r in self.runs]

    def matches(self, start, slot, sector, length):
        index = bisect_right(self.starts, start) - 1
        if index < 0:
            return False
        first, end, found, pos = self.runs[index]
        return (start + length <= end and slot == found
                and (sector == 0 if slot == -1 else sector == pos + start - first))


@dataclass
class Move:
    logical: int
    target: tuple | None
    reused: int
    mask: int = 0


def sealed(directory, event, parent, current):
    """Replay the classification of each sector through the frozen mutation prefix.

    The parent supplies old offsets. A new upper's physical allocation is known
    only from the migration log and is counted separately.
    """
    capture = event["dax"]["capture"]
    stats = capture["compaction"]
    check(current.root["generation"] == capture["generation"] == capture["sealed_generation"] + 1
          == parent.root["generation"] + 2 and parent.root["image_bytes"] == current.root["image_bytes"],
          "wrong parent generation")
    before = {s["slot"]: s for s in stats["pre_sources"]}
    selected = set(stats["plan"]["selected"])
    check(len(before) == len(stats["pre_sources"]) == stats["sources_before"]
          and len(current.sources) == stats["sources_after"] and 0 not in selected
          and selected <= before.keys() and not selected & current.sources.keys(),
          "invalid selection or source count")
    if stats["plan"]["reason"] == "low-liveness":
        low = {i for i, s in before.items() if i and s["sectors"] * 512 * 10 < 3 * s["bytes"]}
        check(low == selected and len(before) < 24 and stats["nodes_before"] < 24
              and sum(before[i]["bytes"] - before[i]["sectors"] * 512 for i in low) >= 32 << 20,
              "wrong auto compaction threshold")

    changes = bytearray(current.root["image_bytes"] // 512)
    for op, start, length in mutations(directory, event):
        check(start + length <= len(changes), "mutation outside image")
        if op != "F":
            changes[start:start + length] = (b"D" if op == "D" else b"W") * length
    live = Counter()
    for start, end, slot, _ in parent.runs:
        if slot > 0:
            live[slot] += changes.count(0, start, end)
    fresh = capture["previous_upper"]["data"]["identity"]
    new = {i for i, s in before.items() if s["identity"] == fresh}
    check(len(new) <= 1 and sum(before[i]["sectors"] for i in new) == changes.count(b"W"),
          "fresh writes differ from pre-compaction index")
    for slot, count in live.items():
        if count:
            check(slot in before and key(before[slot]) == key(parent.sources[slot])
                  and before[slot]["bytes"] == parent.sources[slot]["bytes"]
                  and before[slot]["sectors"] == count, "parent identity or live count changed")
    for slot, source in before.items():
        check(slot == 0 or slot in new or live[slot], "unknown pre-compaction source")
        if slot not in selected:
            check(slot in current.sources and key(source) == key(current.sources[slot])
                  and source["bytes"] == current.sources[slot]["bytes"]
                  and current.root["source_sectors"][slot] == source["sectors"],
                  "unselected source changed")
    for start, end, slot, pos in current.runs:
        if slot in new:
            check(changes.count(b"W", start, end) == end - start, "stale new upper")
        elif slot in before:
            check(changes.count(0, start, end) == end - start
                  and parent.matches(start, slot, pos, end - start), "unselected offset changed")
    untouched = re.compile(b"\x00+")
    for start, end, slot, _ in parent.runs:
        if slot == -1:
            for span in untouched.finditer(changes, start, end):
                check(current.matches(span.start(), -1, 0, span.end() - span.start()),
                      "inherited ZERO became a hole")
    check(sum(changes.count(b"D", a, b) for a, b, slot, _ in current.runs if slot == -1)
          == changes.count(b"D"), "last DISCARD did not seal ZERO")
    return before, selected, new, changes


def relocate(directory, event, parent, current):
    stats = event["dax"]["capture"]["compaction"]
    before, selected, fresh, changes = sealed(directory, event, parent, current)
    data = verified(directory, event["snapshot_id"] + ".migration", event["mutation_trace"]["migration"])
    lines = iter(data.splitlines())
    check(next(lines, None) == HEADER.encode(), "invalid migration columns")
    counts, output = Counter(), Counter()
    moves = {}
    previous = zeros = 0
    for line in lines:
        logical, old, src, new, dst, length, hit = map(int, line.split(b","))
        check(old in selected and previous <= logical and logical + length <= len(changes)
              and 0 < length <= 8 - src % 8 and src >= 8 and (src + length) * 512 <= before[old]["bytes"]
              and hit in (0, 1), "invalid or overlapping migration")
        previous = logical + length
        if old in fresh:
            check(not hit and changes[logical:previous] == b"W" * length, "unwritten private page")
        else:
            check(not any(changes[logical:previous]) and parent.matches(logical, old, src, length),
                  "stale old sector")
        check(current.matches(logical, new, dst, length), "wrong destination sector")
        target = None
        if new == -1:
            check(not hit, "reused ZERO")
            zeros += length
        else:
            check(new > 0 and new not in before and dst >= 8 and dst % 8 == src % 8,
                  "unexpected compact output")
            target = (key(current.sources[new]), dst // 8)
            output[new] += length
        page = (key(before[old]), src // 8)
        move = moves.setdefault(page, Move(logical - src % 8, target, hit))
        mask = ((1 << length) - 1) << (src % 8)
        check((move.logical, move.target, move.reused) == (logical - src % 8, target, hit)
              and not mask & move.mask, "ambiguous physical page")
        move.mask |= mask
        counts[old] += length
    check(counts == {i: before[i]["sectors"] for i in selected}
          and output == {i: current.root["source_sectors"][i] for i in current.sources if i not in before},
          "missing or extra migrated sectors")
    unique = {m.target for m in moves.values() if m.target}
    hits = sum(m.reused for m in moves.values())
    reuse = stats["reuse"]
    check(len(unique) == sum(m.target is not None for m in moves.values())
          and all(m.mask == 255 for m in moves.values() if m.reused)
          and hits * PAGE == reuse["reused_bytes"] and (reuse["state"] == "hit") == bool(hits)
          and counts.total() * 512 == stats["live_bytes"] and zeros * 512 == stats["zero_bytes"]
          and (len(moves) - hits) * PAGE == stats["read_bytes"]
          and (len(unique) - hits) * PAGE == stats["copied_bytes"], "inconsistent relocation accounting")
    row = dict(reason=stats["plan"]["reason"], selected=len(selected), old_pages=len(moves),
               partial_pages=sum(m.mask != 255 for m in moves.values()),
               fresh_sectors=sum(counts[i] for i in fresh), live_bytes=stats["live_bytes"],
               read_bytes=stats["read_bytes"], copied_bytes=stats["copied_bytes"],
               zero_bytes=stats["zero_bytes"], reuse=reuse["state"],
               reused_bytes=reuse["reused_bytes"], wait_ns=reuse["wait_ns"],
               record_bytes=reuse["record_bytes"], elapsed_ns=stats.get("elapsed_ns"))
    return moves, row


def pair(left, right):
    common = left.keys() & right.keys()
    pairs = [(left[k], right[k]) for k in common]
    check(all((a.target is None) == (b.target is None) for a, b in pairs),
          "inconsistent zero detection on immutable page")
    return dict(common_pages=len(common), union_pages=len(left) + len(right) - len(common),
                common_sectors=sum((a.mask & b.mask).bit_count() for a, b in pairs),
                common_whole=sum(a.mask == b.mask == 255 for a, b in pairs),
                both_zero_pages=sum(a.target is None for a, _ in pairs),
                shared_output_pages=sum(a.target is not None and a.target == b.target for a, b in pairs),
                split_output_pages=sum(a.target != b.target for a, b in pairs))


def owners(directory, label, root, pages):
    """Associate a moved logical page with an observed file generation if available."""
    data = verified(directory, label + ".ext4", root["ext4_sha256"])
    blocks = sorted(pages)
    found = {}
    for ino, generation, size, extents in json.loads(data)["files"]:
        for first, count, block in extents:
            for n in range(bisect_left(blocks, block), bisect_left(blocks, block + count)):
                index = first + blocks[n] - block
                if index * PAGE < size:
                    check(blocks[n] not in found, "ambiguous ext4 ownership")
                    found[blocks[n]] = (ino, generation, index, (index + 1) * PAGE <= size)
    return found


def with_retained(view, moved, other):
    """Also identify copies kept at the original physical page by just one reader."""
    sources = {key(s): i for i, s in view.sources.items() if i}
    result = moved.copy()
    for page, move in other.items():
        source, offset = page
        if (page not in moved and move.mask == 255 and source in sources
                and view.matches(move.logical, sources[source], offset * 8, 8)):
            result[page] = Move(move.logical, page, 0, 255)
    return result


def physical(directory, sample, roots, moved, index, ancestors=None):
    """Compare the two VMMs at their own post-compaction locations, even if split."""
    a, b = sample["roots"]
    left, right = moved.get(a, {}), moved.get(b, {})
    if a != b and not ancestors:
        left, right = with_retained(index(a), left, right), with_retained(index(b), right, left)
    readers = sample["readers"]
    check(len(set(readers)) == len(readers) == 2, "expected distinct VM readers")
    known = {tuple(s["identity"]): s["bytes"] for k in (a, b) for s in roots[k]["sources"][1:] if s}
    observed = {}
    for dev, ino, offset, first, second in sample["pages"]:
        k = (dev, ino, offset)
        check(k not in observed and 0 <= offset < known.get((dev, ino), 0) and offset % PAGE == 0
              and all(pfn is None or type(pfn) is int and pfn > 0 for pfn in (first, second)),
              "invalid reader observation")
        observed[k] = first, second

    def pfn(move, side):
        (dev, ino, _), page = move.target
        return observed.get((dev, ino, page * PAGE), (None, None))[side]

    # Require a complete old page redirected on at least one of the two paths.
    # Exclude known ZERO, holes and sector fragments.
    common = {k for k in left.keys() & right.keys()
              if left[k].mask == right[k].mask == 255 and left[k].target and right[k].target
              and left[k].logical == right[k].logical and left[k].logical % 8 == 0}
    pages = {left[k].logical // 8 for k in common}
    x = owners(directory, a, roots[a], pages)
    y = x if a == b else owners(directory, b, roots[b], pages)
    prior = [owners(directory, k, roots[k], pages) for k in set(ancestors or ())]
    counts = Counter()
    for k in common:
        block = left[k].logical // 8
        file = x.get(block)
        if file != y.get(block) or any(file != old.get(block) for old in prior):
            file = None
        first, second = pfn(left[k], 0), pfn(right[k], 1)
        if file:
            counts["full_file_pages" if file[-1] else "tail_pages"] += 1
        if first and second:
            same = first == second
            counts["same_pfn" if same else "different_pfn"] += 1
            if file and file[-1]:
                counts["file_same_pfn" if same else "file_different_pfn"] += 1
        else:
            counts["left_only" if first else "right_only" if second else "neither"] += 1
    return dict(left=a, right=b, readers=" ".join(readers), eligible=len(common),
                one_retained=sum(k in (left[k].target, right[k].target) for k in common),
                **{k: counts[k] for k in ("full_file_pages", "tail_pages", "same_pfn", "different_pfn",
                                          "file_same_pfn", "file_different_pfn", "left_only",
                                          "right_only", "neither")})


def advance(view, prior, moves):
    """Follow an earlier migration only through retained or explicitly moved offsets."""
    sources = {key(s): i for i, s in view.sources.items() if i}
    kept = {}
    for original, prev in prior.items():
        source, page = prev.target
        if step := moves.get(prev.target):
            if step.logical == prev.logical and step.mask == 255 and step.target:
                kept[original] = step
        elif source in sources and view.matches(prev.logical, sources[source], page * 8, 8):
            kept[original] = prev
    return kept


def analyze(folder, run, records):
    directory = folder / "source-trace"
    events = {e["branch_id"]: e for e in run["events"] if e["kind"] == "SNAPSHOT"}
    parents = {e["branch_id"]: e["parent_branch_id"] for e in run["events"] if e["kind"] == "FORK"}
    roots = {k: root for record in records for k, root in record["saved"].items()}

    @lru_cache(maxsize=3)
    def index(k):
        return View(roots[k], directory)

    rows, pairs, samples, later = [], [], [], []
    histories = {}
    for wave, record in enumerate(records):
        moved, names = {}, []
        for k in record["saved"]:
            if k not in events or events[k]["dax"]["capture"]["compaction"] is None:
                continue
            moves, row = relocate(directory, events[k], index(parents[k]), index(k))
            moved[k] = moves
            names.append(k)
            rows.append(dict(wave=wave, branch=k, **row))
        for a, b in combinations(names, 2):
            pairs.append(dict(wave=wave, left=a, right=b, **pair(moved[a], moved[b])))
        # All runtime owners exit at the wave barrier. Hints hold no links.
        for k in names:
            for page, move in moved[k].items():
                if move.reused:
                    check(any(page in moved[w] and not moved[w][page].reused
                              and moved[w][page].mask == 255 and moved[w][page].target == move.target
                              for w in names if w != k), "reused page without a committed sibling")
        for k in record["saved"]:
            histories[k] = {
                cohort: (origin, count, advance(index(k), pages, moved.get(k, {})))
                for cohort, (origin, count, pages) in histories.get(parents.get(k), {}).items()
            }
        for k in record["saved"]:
            for name, digest in events.get(k, {}).get("reader_samples", {}).items():
                sample = json.loads(verified(directory, name, digest))
                check(sample["roots"][0] == k and name == sample["readers"][0] + ".readers"
                      and set(sample["roots"]) <= record["saved"].keys(),
                      "reader receipt belongs to a different wave")
                samples.append(physical(directory, sample, roots, moved, index))
                a, b = sample["roots"]
                for cohort in sorted(histories[a].keys() & histories[b].keys()):
                    start_a, count_a, pages_a = histories[a][cohort]
                    start_b, count_b, pages_b = histories[b][cohort]
                    stats = physical(directory, sample, roots, {a: pages_a, b: pages_b}, index,
                                     ancestors=(start_a, start_b))
                    later.append(dict(origin_wave=cohort[0], cohort=cohort[1],
                                      origin_left=start_a, origin_right=start_b,
                                      initial_left=count_a, initial_right=count_b,
                                      kept_left=len(pages_a), kept_right=len(pages_b), **stats))
        # Separate pages moved for several roots from pages requested by just
        # one. Only the former measure the overlap that reuse can preserve.
        requests = Counter(page for moves in moved.values() for page, m in moves.items()
                           if m.target and m.mask == 255 and m.logical % 8 == 0)
        for k, moves in moved.items():
            for name, shared in (("overlap", True), ("single", False)):
                group = {page: m for page, m in moves.items() if m.target and m.mask == 255
                         and m.logical % 8 == 0 and (requests[page] > 1) == shared}
                if group:
                    histories[k][wave, name] = (k, len(group), group)
        if "held" in record:
            histories = {k: histories[k] for k in record["held"]}
    index.cache_clear()
    return dict(migrations=rows, relocation_pairs=pairs, relocation_pfn=samples, relocation_history=later)
