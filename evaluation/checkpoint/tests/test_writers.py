"""Private context pairing and non-faulting guest page observations."""
import struct

import pytest

from evaluation.checkpoint.probes.stream import PAGE, PRESENT, RECORD
from evaluation.checkpoint.probes.writers import WRITER, WriterCut, stable_frame


def context(pid):
    return RECORD.unpack(WRITER.pack(b"rustc", pid, b"part.bin", ord("@")))


def test_write_context_survives_short_writes_and_detects_multiple_actors():
    cut = WriterCut({"ops": [dict(start=0, end=12, kind="SCORE", index=6)]})
    for i, pid in enumerate((19, 19, 20)):
        pos = 4 * i
        cut.event(pos + 1, (pos, 4, 9, 1, 12, ord("w")), True)
        cut.event(pos + 2, context(pid), True)
        cut.event(pos + 3, (pos, 4, 9, 1, 0, ord("W")), True)
        page = cut.files[9, 1][0]
        assert not page.read and page.mixed == (i == 2)
        assert page.actor == ("SCORE", 6, b"rustc", pid, b"part.bin")
        cut.event(pos + 4, (0, 4, 9, 1, 0, ord("R")), True)
        assert page.read == pos + 4
    assert page.size == 12
    cut.event(13, (0, PAGE, 9, 2, 0, ord("T")), False)
    assert cut.files[9, 1][0] == page
    cut.event(14, (0, 1, 9, 1, 0, ord("-")), False)
    assert page.removed == 14
    cut.event(15, (0, 0, 9, 1, 0, ord("T")), False)
    assert (9, 1) not in cut.files


def test_context_cannot_cross_a_gap_or_a_command_boundary():
    cut = WriterCut({"ops": [dict(start=1, end=3, kind="TOOL", index=1)]})
    row = (0, PAGE, 1, 1, 0, ord("W"))
    with pytest.raises(ValueError, match="missing"):
        cut.event(1, row, False)
    cut.event(1, context(10), False)
    with pytest.raises(ValueError, match="orphan"):
        cut.event(2, context(11), True)
    with pytest.raises(ValueError, match="split"):
        cut.event(2, row, True)


def test_pagemap_changes_and_nonresident_entries_are_unknown():
    def entry(value):
        return struct.pack("<QQ", 0, value)
    first = entry(PRESENT | 7)
    assert stable_frame([first, first], 1) == 7
    for value in (7, PRESENT | 8):
        assert stable_frame([first, entry(value)], 1) is None
    with pytest.raises(ValueError, match="masked"):
        stable_frame([first, entry(PRESENT)], 1)


def test_independent_roots_restore_their_own_ring_pages(monkeypatch):
    import asyncio
    from types import SimpleNamespace as State
    from evaluation.checkpoint import ownership
    from evaluation.checkpoint.writers import Writers

    restored = {}

    def fake_capture(p, pages, cursor, marker, *, gib):
        assert gib == 8
        restored[p.name] = pages, cursor, marker
        return State(meta={})

    monkeypatch.setattr(ownership, "Capture", fake_capture)
    probe = Writers.__new__(Writers)
    probe.active = {}
    probe.frozen = {"first": (9, b"left", [8]), "second": (12, b"right", [7])}
    engine = State(graph={"digest": "g"}, run_id="r")
    for parent in reversed(probe.frozen):
        asyncio.run(probe.start(State(name=parent + "-child", parent=parent, e=engine)))
    assert restored == {"first-child": ([8], 9, b"left"), "second-child": ([7], 12, b"right")}
