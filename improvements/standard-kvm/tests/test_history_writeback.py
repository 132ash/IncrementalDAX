"""Reject stale versions and incomplete writeback evidence."""
from importlib import import_module

import pytest

from evaluation.checkpoint.probes.stream import PAGE
from evaluation.checkpoint.probes.writers import RECORD, WRITER

t = import_module("improvements.standard-kvm.scripts.timeline")


def cut():
    return t.Timeline(dict(ops=[dict(kind="TOOL", index=0, start=0, end=100)],
                           start=0, end=100, missed=0))


def emit(trace, seq, kind, off=0, size=0, extra=0):
    trace.event(seq, (off, size, 1, 2, extra, ord(kind)), True)


def returned(trace, seq, off, size):
    row = RECORD.unpack(WRITER.pack(b"writer", 1, b"file", ord("@")))
    trace.event(seq, row, True)
    emit(trace, seq+1, "W", off, size)


def test_requeue_conversion_and_redirty_do_not_reassign_first_io():
    trace = cut()
    emit(trace, 1, "w", 0, 1500)
    returned(trace, 2, 0, 1500)
    emit(trace, 4, "w", 1000, PAGE-1000)
    returned(trace, 5, 1000, PAGE-1000)
    emit(trace, 7, "w", 0, 10)
    returned(trace, 8, 0, 10)
    emit(trace, 10, "M", 1, 8, 7)
    emit(trace, 11, "b", 0, 8, 1)
    for n, kind in enumerate("QJQK", 12):
        emit(trace, n, kind, 8, PAGE)
    emit(trace, 16, "M", 1, 8, 4)
    emit(trace, 17, "w", 200, 30)
    returned(trace, 18, 200, 30)
    emit(trace, 20, "b", 0, 8)
    emit(trace, 21, "Q", 8, PAGE)
    emit(trace, 22, "K", 8, PAGE)
    first, second = trace.submissions
    assert (first.start, first.full, first.version, first.ended) == (1, 4, 7, 17)
    assert (first.first_issue, first.retries, first.issue, first.completed) == (12, 1, 14, 15)
    assert first.first and first.mapped() and first.converted == 16
    assert not second.first and not second.full and second.repeat_lba and not second.mapped()
    assert trace.validate()["repeat_lba"] == 1


def test_late_conversion_cannot_certify_a_version_rewritten_before_issue():
    trace = cut()
    emit(trace, 1, "w", 0, 3663)
    emit(trace, 2, "M", 1, 8, 7)
    emit(trace, 3, "b", 0, 8, 1)
    emit(trace, 4, "L", extra=1)
    emit(trace, 5, "w", 3663, 433)
    emit(trace, 6, "Q", 8, PAGE)
    emit(trace, 7, "K", 8, PAGE)
    emit(trace, 8, "M", 1, 8, 4)
    emit(trace, 9, "b", 0, 8)
    old, new = trace.submissions
    assert old.io() and old.ended == 5 and not old.mapped()
    assert not new.first and not new.full and new.start == 5


def test_truncation_ends_chain_even_when_the_new_mapping_uses_the_same_sector():
    trace = cut()
    emit(trace, 1, "w", 0, PAGE)
    emit(trace, 2, "M", 1, 8, 7)
    emit(trace, 3, "b", 0, 8, 1)
    emit(trace, 4, "Q", 8, PAGE)
    emit(trace, 5, "K", 8, PAGE)
    emit(trace, 6, "T")
    emit(trace, 7, "w", 0, PAGE)
    emit(trace, 8, "M", 1, 8, 7)
    emit(trace, 9, "b", 0, 8, 1)
    old, new = trace.submissions
    assert old.reused and old.ended == 6 and not old.mapped()
    assert new.allocated == 8 and not new.first


def test_reject_partial_overlapping_or_unpaired_completions():
    trace = cut()
    with pytest.raises(ValueError, match="partial"):
        emit(trace, 1, "K", 8, 512)
    with pytest.raises(ValueError, match="unpaired"):
        emit(trace, 2, "K", 8, PAGE)
    emit(trace, 3, "Q", 8, 2 * PAGE)
    with pytest.raises(ValueError, match="overlapping"):
        emit(trace, 4, "Q", 16, PAGE)
