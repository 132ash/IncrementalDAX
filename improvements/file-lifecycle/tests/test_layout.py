"""Decision-time layout and retained-root invariants."""
from importlib import import_module
from types import SimpleNamespace

import pytest

groups = import_module("improvements.file-lifecycle.scripts.grouping")
edges = import_module("improvements.file-lifecycle.scripts.edges")
report = import_module("improvements.file-lifecycle.scripts.layout")


def layout(blocks, files=None, free=(), key=(1, 2, "old")):
    return SimpleNamespace(index={b: (key, b * 4096) for b in blocks},
                           allocated=lambda b: b not in free, files=files or {})


def test_same_capacity_and_logical_run_order():
    blocks = set(range(11))
    files = {(8, 1): (3 * 4096, [(0, 2, 5), (2, 1, 2)]),
             (8, 2): (6 * 4096, [(0, 1, 4), (4, 2, 9)])}
    spans, regular = groups.file_runs(layout(blocks, files), blocks)
    assert spans == [[5, 6, 2], [9, 10], [4]]
    assert regular == {2, 4, 5, 6, 9, 10}
    control = groups.partition(blocks, groups.runs(blocks), 2)
    files = groups.partition(blocks, spans, 2)
    assert list(map(len, files)) == list(map(len, control)) == [2, 2, 2, 5]
    assert files[:2] == [{5, 6}, {9, 10}] and control[:2] == [{0, 1}, {2, 3}]
    assert set.union(*files) == set.union(*control) == blocks
    with pytest.raises(ValueError, match="overlapping"):
        groups.partition(blocks, [[2, 4], [4, 6]], 2)


def test_release_race_and_generation_reuse():
    bodies = {}
    key = (1, 2, "old")
    initial = layout(range(4))
    groups.join({"a": initial}, bodies, 0)
    child = layout([0, 2], free=[0])
    _, _, _, before, free = groups.join({"a": initial, "b": child}, bodies, 1)
    assert not free[key]
    assert before["mixed_dead"] == before["free_indexed"] == 0
    assert before["retained_elsewhere"] == before["shared"] == 2
    sibling = layout([1, 3], key=(1, 2, "new"))
    _, _, _, after, free = groups.join({"b": child, "c": sibling}, bodies, 1)
    assert free[key] == {0}
    assert after["free_indexed"] == after["free_ancestor"] == 1
    assert after["mixed_dead"] == 2 and not after["shared"]
    child.index[0] = key, 4096
    with pytest.raises(ValueError, match="moving"):
        groups.join({"b": child}, bodies, 2)


def test_threshold_is_per_root_and_union_only_counts_whole_groups():
    # A fully vacated group has no remaining slot. A sibling can pin a
    # different group's entire backing even if a single root would compact.
    big = set(range(groups.CAPACITY + 1))
    body = SimpleNamespace(groups={"file": [big, {-1}, {-2}]})
    roots = {"left": {1: {0, -1}}, "right": {1: big | {-1}}}
    stats = groups.compare({1: body}, roots, {1: big | {-1}}, {1: {0, -1}}, "file", {1: {-1}})
    assert stats["extra_exit_bound"] == 1
    assert stats["whole_exit"] == 1 and not stats["mixed_read"]
    assert stats["auto_roots"] == stats["auto_copy"] == stats["auto_shared"] == 1
    big.remove(groups.CAPACITY)
    assert not groups.compare({1: body}, roots, {1: big | {-1}}, {1: {0}}, "file", {1: set()})["auto_roots"]


def test_temporary_write_requires_completion_and_no_later_allocation():
    page = SimpleNamespace(error=False, prior_io=(), bio=3, verified_io=True, mapping=8,
                           sector=8, completed=6, allocated=2)
    cut = SimpleNamespace(last_alloc={1: 2}, last_write={1: 6})
    root = layout([1], free=[1])
    upper = root.index[1][0]
    assert edges.temp_status(cut, page, root, upper) == "free_indexed"
    assert edges.temp_status(cut, page, root, (1, 2, "new")) == "unknown"
    assert edges.temp_status(cut, page, layout([1]), upper) == "unknown"
    cut.last_alloc[1] = 7
    assert edges.temp_status(cut, page, root, upper) == "reallocated_or_rewritten"
    page.verified_io = False
    assert edges.temp_status(cut, page, root, upper) == "unknown"


def test_truncate_does_not_authorize_discard():
    cut = SimpleNamespace(truncated={(3, 4)})
    old = layout([1, 2, 3])
    new = layout([1, 2, 3], free=[1])
    new.index[2] = (2, 3, "next"), 0
    previous = {(3, 4, b): (b, True) for b in old.index}
    row = edges.inherited(cut, old, new, previous)
    assert row["files"] == 1 and row["pages"] == 3
    assert row["retained_free"] == row["parent_only_allocated"] == row["retained_allocated"] == 1


def test_split_page_and_deleted_handles():
    layout = edges.Layout.__new__(edges.Layout)
    layout.index, layout.pending = {}, None
    layout.visitor("v1")(0, 0, 4)
    with pytest.raises(ValueError, match="split"):
        layout.visitor("v2")(4, 4, 4)
    f = dict(identity=[1, 2], links=0, names=0, fds=2, maps=1, allocated=4096)
    r = dict(usage_after=dict(files=[f], missed=0))
    stats, _ = report.usage(r, "after", {(1, 2): "body"}, set())
    assert stats["body"] == stats["open_deleted"] == stats["outside_roots"] == 4096
