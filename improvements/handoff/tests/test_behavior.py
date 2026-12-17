"""The public tables and the archived-event reducer can be checked without a VM."""

from collections import Counter
import csv
from pathlib import Path
from random import Random

import numpy as np
import pytest

from improvements.handoff.scripts.behavior import (
    FIELDS, RECORD, insert, overlap, summarize, windows,
)


def row(tag, inode=1, offset=0, size=0, *, gen=2, extra=0):
    return RECORD.pack(offset, size, inode, gen, extra, ord(tag))


def test_cursor_search_keeps_ambiguity_and_checks_global_order():
    raw = row("W", 1, size=4) + row("W", 2, size=4) + row("R", size=7)
    rows = np.frombuffer(raw, dtype=FIELDS)
    e = dict(pages=dict(W=1, W_bytes=4))
    (_, info, data), = windows(rows, [e], 0)
    assert info["cursor_choices"] == 2 and not info["mutations_known"] and data is None
    matched = list(windows(rows, [e, e], 0))
    assert [x[2] for x in matched] == [raw[:32], raw[32:64]]
    assert [x[1]["cursor_choices"] for x in matched] == [1, 1]
    with pytest.raises(ValueError, match="no matching"):
        list(windows(rows, [dict(pages=dict(W=1, W_bytes=12))], 0))


def test_parent_match_handles_ring_skip_without_matching_other_branches():
    data = b"".join(row("-", i) for i in range(100))
    parent, child = data + row("W", size=3), data[40*32:] + row("W", size=4)
    assert overlap(parent, child) == 60
    assert overlap(None, child) == 0
    with pytest.raises(ValueError, match="ambiguous"):
        overlap(data + data, child)


def test_exact_intervals_do_not_fill_gaps_or_count_new_bytes_twice():
    rng = Random(0)
    spans, used = [], set()
    for _ in range(1000):
        off = rng.randrange(10000)
        end = off + rng.randrange(1, 200)
        extent = set(range(off, end))
        assert insert(spans, off, end) == len(extent & used)
        used |= extent
        assert sum(b - a for a, b in spans) == len(used)
        assert all(a[1] < b[0] for a, b in zip(spans, spans[1:]))


def summarize_rows(raw, inherited=None):
    counts = Counter()
    for _, size, _, _, _, tag in RECORD.iter_unpack(raw):
        counts[chr(tag)] += 1
        if tag == ord("W"):
            counts["W_bytes"] += size
    event = dict(event_id="e1", kind="SCORE", pages=counts)
    return summarize([(event, {}, raw)], inherited or {})[0]


def test_repeated_page_visits_and_repeated_bytes_are_distinct():
    writes = (row("N") + row("W", size=2048) + row("W", offset=2048, size=2048)
              + row("W", offset=2000, size=64) + row("W", offset=8192, size=20)
              + row("L", extra=1))
    result = summarize_rows(writes)
    assert result["adjacent"] == 1 and result["adjacent_bytes"] == 2048
    assert result["repeat_visits"] == 2 and result["repeat_bytes"] == 64
    assert result["merged_full"] == 1 and result["single_full"] == 0
    assert result["runs"] == result["live_pages"] == 2 and result["tail_pages"] == 1
    assert result["replaced"] == 1 and result["live_bytes"] == 4116
    assert result["d_upper_pages"] == 0


def test_truncate_free_generation_and_d_upper_bound():
    writes = (row("N") + row("W", size=4096) + row("X")
              + row("T", gen=3) + row("W", size=4096, gen=3)
              + row("W", 2, size=4096) + row("W", 3, size=4096)
              + row("P", 3) + row("W", 4, size=4096, extra=1)
              + row("W", 5, size=4096) + row("W", 6, size=4096) + row("A", 6, extra=10))
    result = summarize_rows(writes, {(5, 2): 10})
    assert result["files"] == 7 and result["live_pages"] == 6
    assert result["new_bytes"] == result["truncated_bytes"] == 4096
    assert result["single_full"] == 6 and result["d_upper_pages"] == 1
    assert result["P"] == result["A"] == result["direct"] == result["X"] == 1


def test_public_archive_reduction():
    def read(name):
        path = Path(__file__).resolve().parents[3] / "improvements/handoff/results" / f"behavior_{name}.csv"
        with path.open() as f:
            return list(csv.DictReader(f))

    branches = {x["branch"]: x for x in read("branches")}
    assert set(branches) == {"g0r2", "g1r2", "g2r0", "g2r1", "trunk1", "trunk2"}
    first = branches["trunk1"]
    assert [int(first[k]) for k in ("W", "W_bytes", "pairs", "adjacent", "adjacent_bytes")] == [
        814225, 2182473010, 807209, 184823, 1530971078,
    ]
    tools = read("tools")
    assert len(tools) == 26 and all(t["cursor_choices"] == "1" for t in tools)
    for branch, summary in branches.items():
        assert summary["mutations_known"] == "True" and summary["d_upper_pages"] == "0"
        for name, keys in [("tools", ["W", "W_bytes", "new_bytes", "truncated_bytes", "repeat_bytes"]),
                           ("files", ["files", "live_bytes", "live_pages", "merged_full", "tail_pages"]),
                           ("runs", ["runs"])]:
            rows = [r for r in read(name) if r["branch"] == branch]
            for key in keys:
                assert sum(int(r[key]) for r in rows) == int(summary[key])
        assert sum(int(r["length"]) * int(r["runs"]) for r in rows) == int(summary["live_pages"])


def test_reread_requires_same_generation_and_precedes_local_changes():
    from collections import defaultdict
    from improvements.handoff.scripts.behavior import File, rereads, snapshot

    def observe(view, branch, raw):
        cursor = dict(cursor_choices=1, start_min=0, records=len(raw) // 32)
        aligned = [(dict(event_id="e2", kind="SCORE"), cursor, None)]
        tables = defaultdict(list)
        observed = rereads(view, raw, aligned, set(), dict(graph="g", parent="p", branch=branch), tables)
        return observed, {r["origin"]: r for r in tables["rereads"]}

    base = File(size=0)
    base.write("e0", 0, 2 * 4096 + 10, False, Counter())
    parent = snapshot("p", {(1, 2): base}, {})
    child, result = observe(parent, "a",
        row("R", size=13, gen=3) + row("R", size=7)
        + row("W", offset=128, size=8) + row("R", size=10)
        + row("F", offset=1, size=1) + row("T", offset=8192)
        + row("R", offset=8192, size=8))
    p = result["p"]
    assert p["read_bytes"] == 7 and p["modified_after_read"] == p["read_pages"] == 1
    assert p["read_after_change"] == 2 and p["fault_only"] == p["first_modified"] == 1
    _, sibling = observe(parent, "b", row("R", size=8202))
    assert sibling["p"]["read_pages"] == 3 and sibling["p"]["tail_reads"] == 1

    replacement = File(size=8192)
    replacement.write("e1", 128, 8, False, Counter())
    second = snapshot("a", {(1, 2): replacement}, child)
    _, grandchild = observe(second, "c", row("R", size=10) + row("R", offset=4096, size=7))
    assert grandchild["p"]["parent_pages"] == grandchild["p"]["read_pages"] == 1
    assert grandchild["a"]["read_pages"] == 1 and grandchild["a"]["overlap_pages"] == 0


def test_ambiguous_read_window_stays_unknown():
    from collections import defaultdict
    from improvements.handoff.scripts.behavior import rereads

    tables = defaultdict(list)
    assert rereads({}, b"", [({}, dict(cursor_choices=2), None)], set(), {}, tables) is None
    assert tables["rereads"] == [dict(aligned=False)]


def test_public_reread_ranges_partition_each_version():
    from collections import defaultdict
    import gzip

    base = Path(__file__).resolve().parents[3] / "improvements/handoff/results"
    totals, order = defaultdict(Counter), {}
    with gzip.open(base / "behavior_ranges.csv.gz", "rt") as f:
        for r in csv.DictReader(f):
            key = r["parent"], r["branch"], r["origin"]
            first, end = int(r["first"]), int(r["end"])
            identifier = key, r["file_id"]
            assert order.get(identifier, 0) <= first < end
            order[identifier] = end
            metric = ("read_pages" if r["first_read"] else "fault_only" if r["first_fault"]
                      else "first_modified" if r["changed"] else "no_observation")
            totals[key][metric] += end - first
            totals[key]["parent_pages"] += end - first
    with (base / "behavior_rereads.csv").open() as f:
        for r in csv.DictReader(f):
            key = r["parent"], r["branch"], r["origin"]
            assert all(int(r[k]) == v for k, v in totals.pop(key).items())
    assert not totals
