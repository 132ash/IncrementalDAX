"""Read-before-truncate and cache evidence cannot be supplied by a later event."""
from importlib import import_module
from types import SimpleNamespace

import pytest

from evaluation.checkpoint.probes.branches import BranchPage
from evaluation.checkpoint.probes.stream import PAGE

rw = import_module("improvements.history-reuse.scripts.rewrite")
OPS = [dict(kind="TOOL", index=3, start=1, end=15)]
OLD = PAGE + 1
NEW = PAGE + 2
LOG = [(2, "R", 0, OLD, 0), (3, "V", 0, 0, 0), (4, "T", 0, 0, 0),
       (5, "+", 0, 1, 7), (8, "w", 0, PAGE, 7), (9, "+", 1, 1, 8),
       (12, "w", PAGE, 2, 8), (14, "W", 0, NEW, 0)]


def test_must_read_in_same_tool_before_invalidation_and_confirm_success():
    with pytest.raises(ValueError, match="same-tool"):
        rw.episode(LOG, [dict(OPS[0], start=2)], OLD)
    with pytest.raises(ValueError, match="same-tool"):
        rw.episode(LOG, OPS, OLD + 1)
    with pytest.raises(ValueError, match="lifetime"):
        rw.episode(LOG[:-1], OPS, OLD)
    with pytest.raises(ValueError, match="lifetime"):
        rw.episode(LOG[:3] + [(5, "N", 0, 0, 0)] + LOG[3:], OPS, OLD)


def test_reject_nonzero_truncate_and_replaced_cache_entry():
    with pytest.raises(ValueError, match="nonzero truncate"):
        rw.episode(LOG[:2] + [(4, "T", 1, 0, 0)] + LOG[3:], OPS, OLD)
    with pytest.raises(ValueError, match="cache page"):
        rw.episode(LOG[:4] + [(6, "-", 0, 1, 7)] + LOG[4:], OPS, OLD)


def test_unsaved_writeback_excludes_tail_and_requires_correct_frame_and_conversion():
    key = 5, 2
    old = rw.obs.File(key, OLD, b"old", (b"x",), (2,), (19,), (), b"x")
    pages = {}
    for i, n in enumerate((PAGE, 2)):
        pages[i] = BranchPage(pfn=7+i, spans=[(0, n)], valid=n, last_bytes=n, digest=b"x",
                              version=8+i*4, success=14, actor=("TOOL", 3), links=1,
                              allocated=16, attrs=7, conversion=1, bio=17, issue=18, first_issue=18,
                              mapping=32+8*i, sector=32+8*i, completed=19, initialized=20,
                              confirmed=True)
    cut = SimpleNamespace(log={key: LOG}, files={key: pages}, lengths={key: NEW}, unknown=set(),
                          pending={}, written={key: NEW}, success={key: NEW})
    args = ("parent", "pruned", key, cut, dict(ops=OPS, cut=None),
            {"parent": {key: old}}, {"parent": {key: 3}}, [])
    row = rw.summarize(*args)
    assert row["same"] == row["moved_same"] == row["full"] == 1
    assert row["io_pages"] == row["cache_adds"] == 2
    assert row["sealed_same"] is row["same_dax_any"] is None
    pages[1].initialized = 0
    with pytest.raises(ValueError, match="allocation"):
        rw.summarize(*args)
    pages[0].pfn = 8
    with pytest.raises(ValueError, match="cache page"):
        rw.summarize(*args)
