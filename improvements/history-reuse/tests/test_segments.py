"""Sample-only selection, occurrence counts and equal-budget controls."""
from importlib import import_module

import pytest

s = import_module("improvements.history-reuse.scripts.segments")


def digest(n, key=0):
    return key.to_bytes(8, "big") + n.to_bytes(24, "big")


def test_votes_cover_distinct_samples_once_and_ties_use_segment_order():
    index = {"a": [1, 2, 3, 256], "b": [257], "c": [512]}
    assert s.choose(set("abc"), index, 4, 4, False) == ([1, 2], 2, 0)
    assert s.choose(set("ac"), index, 4, 1, False) == ([0], 1, 1)
    assert s.choose(set("abc"), index, 4, 4, True) == ([1, 2, 0, 3], 2, 0)


def test_orders_have_equal_indexes_but_different_manifest_locality():
    parent = [(i, digest(i, 1)) for i in range(257)]
    parent[0] = (0, digest(0))
    child = [(i, p[1]) for i, p in enumerate([parent[0], parent[-1], parent[-1]])]
    parent[1], parent[-1] = parent[-1], parent[1]
    results = list(s.compare(parent, child))
    assert len(results) == 12 and {r["index_entries"] for r in results} == {1}
    rows = {r["order"]: r for r in results if r["limit"] == 4 and r["rate"] == 64}
    assert rows["file"]["hits"] == 3 and rows["lba"]["hits"] == 1
    extra = rows["lba_near"]
    assert extra["neighbors"] == 1 and extra["manifest_bytes"] == 257 * 40
    assert extra["hits"] == extra["possible"] == 3 and extra["unique_hits"] == 2
    assert extra["verify_bytes"] == 6 * s.PAGE and extra["old_blocks"] == 2


def test_common_keys_dropped_and_empty_queries_cannot_use_oracle():
    parent = [(i, digest(1)) for i in range(33)] + [(33, digest(2, 16))]
    child = [(i, digest(1)) for i in range(256)] + [(256, digest(2, 16))]
    for r in s.compare(parent, child):
        assert r["dropped_keys"] == 1 and r["possible"] == 257
        assert r["hits"] == r["manifests"] == int(r["rate"] == 16)
        assert r["unserved"] == 2 - r["hits"]
        assert r["empty"] == int(r["rate"] == 64)
    with pytest.raises(ValueError, match="owners"):
        list(s.compare(parent, child + [child[0]]))


def test_total_read_budget_uses_lba_prefix_and_charges_repeated_manifest():
    parent = [(i, digest(i)) for i in reversed(range(16))]
    child = [(i, digest(i)) for i in range(256)] + [(256, digest(0))]
    for cap in (0, 15, 16, 17, 100):
        r = s.budgeted_lba(parent, child, 64, cap)
        assert r["hits"] == min(17, cap) and r["checks"] == min(32, cap)
        assert r["manifest_bytes"] == r["checks"] * 40
        assert r["long_pages"] == (16 if cap >= 16 else 0)


def test_budget_prioritizes_votes_over_neighbors_and_over_second_choices():
    parent = [(i, digest(i)) for i in range(3*s.SIZE)]
    child = [(0, digest(0)), (1, digest(257))] + [(i, digest(900, 1)) for i in range(2, 256)]
    child.append((256, digest(512)))
    result = s.budgeted_lba(parent, child, 64, 257)
    assert result["hits"] == 2 and result["neighbors"] == 0 and result["checks"] == 257
    assert s.budgeted_lba(parent, child, 64, 768)["hits"] == 3
    assert s.budgeted_lba(parent, child, 64, 769)["neighbors"] == 1


def test_longer_control_changes_both_query_and_parent_segments_only():
    parent = [(i, digest(i, 1)) for i in range(1024)]
    parent[0] = 0, digest(0)
    child = [*parent[:1]] + [(i, digest(1025, 1)) for i in range(1, 512)] + [parent[-1]]
    narrow = s.budgeted_lba(parent, child, 64, 1024)
    wide = s.budgeted_lba(parent, child, 64, 1024, width=1024)
    assert (narrow["queries"], narrow["hits"]) == (3, 1)
    assert (wide["queries"], wide["hits"]) == (1, 2)
    assert wide["index_bytes"] == narrow["index_bytes"] == s.ENTRY
