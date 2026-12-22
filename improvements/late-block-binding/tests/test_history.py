"""W controls and event-order checks. No private traces or guest required."""
from importlib import import_module

import pytest

from evaluation.checkpoint.probes.stream import PAGE, RECORD

h = import_module("improvements.late-block-binding.scripts.history")


def event(kind, offset=0, size=0, extra=0):
    return offset, size, 9, 3, extra, ord(kind)


def write(start, count, frame=5):
    return [event("w", start, count, frame), event("W", start, count)]


def replay(writes, io):
    start = [event("N"), event("+", 0, 1, 5), *writes]
    rows = [*start, event("S", 1, PAGE, 3), event("C", extra=h.DELAYED), event("I", PAGE, 1),
            event("E", 2, PAGE, 3), event("M", 1, 8, 7), event("b", 0, 8, 1),
            *io, event("M", 1, 8, 4), event("Z", 3, PAGE, 3)]
    meta = dict(start=0, ops=[dict(start=0, end=len(start))], missed=0,
                before_save=len(start), cut=len(rows))
    cut = h.Cut()
    return cut, cut.replay(rows, meta)[9, 3, 0]


@pytest.mark.parametrize("kinds,size,expected", [
    ("", PAGE, "unknown"), ("Q", PAGE, "unknown"), ("QK", PAGE // 2, "unknown"),
    ("QJQK", PAGE, "ordinary"),
])
def test_pre_bio_or_partial_request_cannot_establish_an_ordinary_write(kinds, size, expected):
    cut, page = replay(write(0, PAGE), [event(k, 8, size) for k in kinds])
    assert h.ordinary(page) == expected
    if expected == "ordinary":
        assert page.retries == 1 and h.exclusion(cut, (9, 3, 0), page) == "observed"


@pytest.mark.parametrize("frame,extra,reason", [
    (5, [], "observed"), (6, [], "frame_unconfirmed"), (5, [event("U", 0, 1)], "frame_unconfirmed"),
])
def test_partial_writes_preserve_intermediate_frame_changes(frame, extra, reason):
    writes = write(0, 1) + extra + write(1, PAGE - 1, frame)
    cut, page = replay(writes, [event(k, 8, PAGE) for k in "QK"])
    assert page.size == PAGE and page.first_bytes == 1
    assert "first_full_head" not in cut.first
    assert h.exclusion(cut, (9, 3, 0), page) == reason


def test_first_candidate_not_reselected_after_invalidation():
    writes = write(0, PAGE) + [event("X"), event("N"), event("+", 0, 1, 7)] + write(0, PAGE, 7)
    cut, page = replay(writes, [event(k, 8, PAGE) for k in "QK"])
    old = cut.first["first_full_head"][1]
    assert old is not page and h.ordinary(old) == "unknown"
    assert cut.invalid["no_bio_seen"] == 1


def test_grandchild_excludes_parent_reads_and_post_freeze_invalidations():
    # Page 0 read only by the intermediate VM. Page 1 overwritten before the cut.
    # The cut still contains page 2 despite the resumed parent's truncate.
    prev = dict(start=31, cut=33, missed=0)
    data = b"".join(RECORD.pack(*r) for r in [event("R", 0, 1), event("w", PAGE, 1), event("T")])
    child = dict(start=33, end=34, missed=0, ops=[dict(start=33, end=34, kind="TOOL")])
    read = RECORD.pack(*event("R", PAGE, 2 * PAGE))
    pages = {(9, 3, i) for i in range(3)}
    assert h.read_keys((child, read), pages, (prev, data)) == {(9, 3, 2)}
    with pytest.raises(ValueError, match="broken lineage"):
        h.read_keys((child, read), pages, (dict(prev, cut=34), data))


def test_intermediate_retirement_requires_truncate_then_free_before_freeze():
    meta = dict(start=3, cut=5)
    prefix = RECORD.pack(*event("T")) + RECORD.pack(*event("X"))
    pages = {(9, 3, 0), (9, 4, 0)}
    assert h.retired((meta, prefix), pages) == {(9, 3, 0)}
    assert not h.retired((dict(meta, cut=4), prefix), pages)
