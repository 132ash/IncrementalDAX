"""Synthetic events distinguish demand, lost residency, file versions and PFN coverage."""
from hashlib import sha256
from types import SimpleNamespace

import pytest

from evaluation.checkpoint.probes.stream import PAGE, RECORD
from improvements.rollouts.sharing.refill.scripts import pages, probe


FILE = (17, 3)
A, B = (*FILE, 0), (*FILE, 1)
BINDING = dict(kind=0, slot=1, identity=[8, 41], binding=9, generation=4,
               offset=20 * PAGE, length=4 * PAGE)
LIVE = {A: (8, 41, PAGE), B: (8, 41, 2 * PAGE)}


def row(kind, off=0, count=1, extra=0, tool=True):
    return kind, FILE, off, count, extra, tool


def writes(size=2 * PAGE):
    count = (size + PAGE - 1) // PAGE
    return [row("+", count=count, extra=100),
            *(row("w", i*PAGE, min(PAGE, size-i*PAGE), 100+i) for i in range(count)),
            row("W", count=size)]


def test_layout_and_tail():
    raw = RECORD.pack(0, 2 * PAGE + 7, *FILE, 0, ord("W")) + RECORD.pack(0, 2, 8, 1, 0, ord("W"))
    root = SimpleNamespace(inode=lambda *_: (2*PAGE + 7, []),
                           resolve=lambda k: (*LIVE[k], 9, 4) if k in LIVE else None)
    files = probe.layout(root, raw, dict(start=10, cut=11, sha256=sha256(raw).hexdigest()))
    assert files == [[*FILE, 2*PAGE + 7, [[0, 2, 8, 41, PAGE]]]]
    sizes, live = pages.index(files, [BINDING])
    assert live == LIVE
    _, _, counts = pages.parent([row("T"), *writes(2*PAGE+7)], sizes, live)
    assert (counts["eligible"], counts["tail"]) == (2, 1)
    with pytest.raises(ValueError, match="incremental extent"):
        pages.index(files, [dict(BINDING, slot=0)])


def test_lost_at_cut_and_lost_on_one_successor():
    live, cache, counts = pages.parent([*writes(), row("-", extra=100)], {FILE: 2 * PAGE}, LIVE)
    assert counts["ordinary"] == counts["evicted"] == 1
    left = [row("+", extra=200), row("-", 1, extra=101), row("+", 1, extra=201),
            row("R", PAGE - 1, 2)]
    right = [row("+", extra=300), row("F"), row("F", 1)]
    a, b = (pages.child(rows, live, cache, []) for rows in (left, right))
    assert a["refill"] == {A, B} and b["refill"] == {A}
    assert a["tool_refill"] == {B} and not b["tool_refill"]
    assert b["hot"] == {B} and cache.resident == {B: 101}
    assert pages.pairing({A, B}, {A: 221}, {A: 89, B: 33}) == dict(pages=2, same=0, distinct=1, unknown=1)


def test_prefetch_stale_and_control_are_not_evidence():
    rows = [row("+", extra=4), row("-", extra=5), row("+", extra=6), row("R"),
            row("+", 1, extra=9), row("R", PAGE, extra=1), row("F", 1, tool=False)]
    observed = pages.child(rows, LIVE, pages.Cache(), [])
    assert observed["demand"] == {A}
    assert not observed["refill"] and not observed["hot"]


@pytest.mark.parametrize("change", [row("T"), row("P"), row("w"), row("W", tool=False),
                                    row("A", count=PAGE, extra=10), row("X"), row("N")])
def test_change_cannot_reuse_old_version(change):
    records = [row("+", extra=5), row("R"), change, row("F")]
    first = pages.child(records, LIVE, pages.Cache(), [])
    assert A in first["demand"] and A not in first["at_sample"]
    second = pages.child(records[2:], LIVE, pages.Cache(), [])
    assert A not in second["demand"]


def test_dax_only_resolves_tool_demand_in_bound_source():
    def demand(kind, gen=4):
        return "D", (9, gen), 21*PAGE, 2*PAGE, kind, True
    state = pages.child([row("P"), demand(1)], LIVE, pages.Cache(), [BINDING])
    assert state["dax"] == {B}
    assert not pages.child([demand(3)], LIVE, pages.Cache(), [BINDING])["dax"]
    with pytest.raises(ValueError, match="foreign DAX"):
        pages.child([demand(2, gen=3)], LIVE, pages.Cache(), [BINDING])


def test_only_tool_windows():
    raw = RECORD.pack(0, PAGE, *FILE, 0, ord("R")) * 4
    meta = dict(start=3, ops=[dict(kind="TOOL", start=4, end=5), dict(kind="VERIFY", start=5, end=6)])
    assert [r[-1] for r in pages.records(meta, raw, 7)] == [False, True, False, False]


@pytest.mark.parametrize("events", [
    [row("+", extra=2), row("-", extra=2), row("T"), *writes()],
    [*writes()[:-1], row("W", count=2*PAGE, extra=1)],
    [row("+", extra=3), row("w", count=PAGE, extra=4), row("W", count=PAGE)],
    [row("+", extra=3), row("W", count=PAGE)],
    [row("+", extra=3), row("w", count=5, extra=3), row("W", count=4)],
])
def test_unproven_write_cannot_establish_eligibility(events):
    live, _, counts = pages.parent(events, {FILE: 2*PAGE}, LIVE)
    assert not live and counts["excluded"] == counts["written"] > 0


def test_dax_rebuild_and_mixed_paths():
    def dax(i, kind):
        return "D", (9, 4), (21+i)*PAGE, PAGE, kind, True
    live, cache, _ = pages.parent(writes(), {FILE: 2*PAGE}, LIVE)
    left = [row("F"), row("-", 0, 2, 100), dax(0, 1), dax(1, 2)]
    right = [row("R", count=2*PAGE), row("-", extra=100, tool=False), dax(0, 1)]
    a, b = (pages.child(r, live, cache, [BINDING]) for r in (left, right))
    stats = pages.comparisons((a, b), [{}, {B: 11}], [{A: 12, B: 13}, {A: 12}], cache)
    assert stats["both_dax_refilled"]["same"] == stats["both_dax_copied"]["same"] == 1
    assert stats["tool_both_dax_refilled"]["pages"] == 0
    assert stats["both_read_before_loss"] == 1
    assert stats["both_read_before_dax_copy"]["same"] == 1
    assert stats["dax_and_inherited"]["distinct"] == 1
    assert stats["one_dax_refilled"]["distinct"] == 1
    assert a["dax_copy"] == {A} and a["dax_refill"] == {A, B}
    assert a["tool_dax"] == {A, B} and not b["tool_dax"]


def test_reread_requires_an_ordered_chain_for_the_same_incarnation():
    live, cache, _ = pages.parent(writes(), {FILE: 2*PAGE}, LIVE)
    loss, add = row("-", extra=100), row("+", extra=100)
    copy = ("D", (9, 4), 21*PAGE, PAGE, 1, True)
    fault = (*copy[:4], 2, True)
    def scan(*events):
        return pages.child(events, live, cache, [BINDING])
    assert scan(row("R"), loss, add, row("F"))["reread"] == {A}
    assert not scan(row("R"), loss, add, loss, add, row("R"))["reread"]
    assert not scan(row("F"), row("U"), add, loss, copy)["dax_reread"]
    assert not scan(loss, row("R"), copy)["dax_recopy"]
    before = scan(row("R"), copy, loss, fault)
    after = scan(row("F"), loss, copy)
    stats = pages.comparisons((before, after), [{}, {}], [{A: 21}, {A: 21}], cache)
    assert stats["both_read_before_loss"] == 1
    assert stats["both_read_before_dax_copy"]["pages"] == 0


def test_frame_alias_and_repeated_eviction():
    live, cache, _ = pages.parent(writes(), {FILE: 2*PAGE}, LIVE)
    with pytest.raises(ValueError, match="guest frame"):
        pages.child([row("+", extra=101), row("R")], live, cache, [])
    rows = [row("-", extra=100), row("+", extra=100), row("F"), row("-", extra=100)]
    a = pages.child(rows, live, cache, [])
    b = pages.child(rows[:-1], live, cache, [])
    assert a["tool_refill"] == b["tool_refill"] == {A}
    assert not a["at_sample"] and A in b["at_sample"]
    result = pages.comparisons((a, b), [{}, {A: 88}], [{}, {}], cache)
    assert result["tool_both_refilled"]["unknown"] == 1
    with pytest.raises(ValueError, match="host frame"):
        pages.comparisons((a, b), [{}, {A: 88}], [{B: 88}, {}], cache)


def test_no_new_demand_during_frame_observation():
    from improvements.rollouts.sharing.refill.scripts.during import through_sample
    data = b"".join(RECORD.pack(0, 1, *FILE, 0, ord(tag)) for tag in "R+-URFD")
    meta = dict(start=10, ops=[dict(kind="TOOL", start=10, end=17)])
    window = dict(start=11, end=17)
    assert "".join(row[0] for row in through_sample(meta, data, window)) == "R+-U"


def test_sweep_needs_two_matching_versions():
    from improvements.rollouts.sharing.refill.scripts.during import classify
    left = {A: (12, "inherited"), B: (13, "tool_refill")}
    right = {A: (12, "inherited"), B: (14, "tool_refill")}
    state = classify(left, right)
    assert state["inherited_same"] == {A} and state["rebuilt_distinct"] == {B}
    del left[A]
    left[B] = (13, "inherited")
    state = classify(left, right)
    assert state["mixed_distinct"] == {B} and not state["inherited_same"]
