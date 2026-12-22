"""Synthetic cuts in the guest probe's field order. No VM or private input."""
from importlib import import_module

import pytest

op = import_module("improvements.page-cache-ownership.scripts.opportunity")
DIRTY = op.DIRTY | op.BH_DIRTY | op.VALID | op.EXCLUSIVE


def row(tag, off=0, size=0, extra=0, gen=3):
    return off, size, 7, gen, extra, ord(tag)


def write(off, length):
    return [row("w", off, length), row("W", off, length)]


def replay(before, scan, sync=(), missed=0):
    rows = [*before, row("S", 10, 4096, 3), *scan, row("E", 20, 4096, 3),
            *sync, row("Z", 5, 4096, 3)]
    meta = dict(start=100, cut=100 + len(rows), before_save=100 + len(before),
                ops=[dict(start=100, end=100 + len(before))], missed=missed)
    cut = op.Cut()
    return cut, cut.replay(rows, meta)


# A delayed tail was written and initialized before a second append.
TAIL = [row("N"), *write(0, 3586), row("M", 1, 16, 7), row("b", 0, 16, 1)]
FINISH = [row("Q", 16, 4096), row("K", 16, 4096), row("M", 1, 16, 4)]
APPEND = write(3586, 510)
SCAN = [row("C", 0, 16, DIRTY), row("I", 4096, 1)]
SYNC = [row("b", 0, 16), *(row(k, 16, 4096) for k in "QJQK")]


def test_completed_tail_then_append_and_requeue():
    cut, pages = replay(TAIL + FINISH + APPEND, SCAN, SYNC + [row("K")])
    page = pages[7, 3, 0]
    assert (page.spans, page.last_bytes) == ([(0, 4096)], 510)
    assert page.prior_io == (102, 105, 106, 107)
    assert page.prior_io[-1] < page.initialized < page.version < cut.cut
    assert cut.end < page.bio < page.first_issue < page.issue < page.completed
    assert page.retries == 1 and page.verified_io
    assert cut.requests["sync"] == dict(Q=2, Q_bytes=8192, J=1, J_bytes=4096,
                                        K=1, K_bytes=4096, K_empty=1)
    assert page.status(cut.end) == "dirty_pending"
    assert page.rejection(0) == "guest_upper"
    assert page.rejection(1) == "guest_busy"


def test_rewrite_before_prior_issue_remains_ambiguous_after_later_completion():
    _, pages = replay(TAIL + APPEND + FINISH + SYNC, [row("C", 0, 16, op.VALID), SCAN[1]])
    page = pages[7, 3, 0]
    assert page.error and page.completed and not page.verified_io


@pytest.mark.parametrize("change,reason", [
    (row("M", 1, 16, 7, gen=4), "unconfirmed"),  # another generation reused the block
    (row("M", 1, 24, 4), "unconfirmed"),
    (row("U", 0, 1), "replaced"),
    (row("Q", 17, 512), "unconfirmed"),
])
def test_changed_identity_or_unattributed_io_blocks_promotion(change, reason):
    _, pages = replay(TAIL + FINISH + APPEND + [change], SCAN, SYNC)
    assert pages[7, 3, 0].rejection(0) == reason


@pytest.mark.parametrize("tag", "THXNV")
def test_invalidation_retires_both_registration_and_sector(tag):
    cut, pages = replay(TAIL + FINISH + [row(tag)], SCAN)
    assert not pages and not cut.owners
    assert cut.stats["invalidated_bytes"] == 3586


def test_equal_counts_do_not_hide_wrong_write_range():
    cut, pages = replay([row("w", 1, 50), row("W", 2, 50)], SCAN)
    assert not pages and cut.stats["range_mismatches"] == 1
    assert cut.stats["unknown_bytes"] == 50 and not cut.stats["unmatched_bytes"]


@pytest.mark.parametrize("scan,missed,reason", [
    (SCAN, 1, "mixed cut or device"),
    ([row("!")], 0, "lost or unknown"),
    (SCAN[::-1], 0, "invalid census order"),
    ([SCAN[0], *SCAN], 0, "duplicate census"),
    ([row("I", 4095, 1)], 0, "stale file version"),
])
def test_invalid_observation_is_not_an_empty_cut(scan, missed, reason):
    with pytest.raises(ValueError, match=reason):
        replay(write(0, 4096), scan, missed=missed)
