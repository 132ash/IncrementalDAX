"""Counters distinguish a repeated page from an extra copy and from a later read."""
from hashlib import sha256
from importlib import import_module
from types import SimpleNamespace

import pytest

b = import_module("improvements.post-fork-sharing.scripts.branches")


def page(data=b"a", **fields):
    props = dict(digest=sha256(data).digest(), valid=b.PAGE, links=1, version=1, success=2,
                 confirmed=True, verified_io=True, conversion=1, completed=4, initialized=5,
                 read=6, sector=16, mapping=16, actor=("TOOL", 0, b"git", 1, b"dex.lock"), mixed=False)
    return SimpleNamespace(**(props | fields))


def sample(cmd="x", end=10, start=12):
    path = dict(id="s", ops=[dict(command=cmd)])
    meta = dict(ops=[dict(end=5, event_id="e1"), dict(end=9, event_id="e2")])
    events = [dict(branch_id="s", kind="TOOL", start_ns=0, end_ns=end, event_id="e1"),
              dict(branch_id="s", kind="VERIFY", start_ns=start, end_ns=start+1, event_id="e2"),
              dict(branch_id="s", kind="RELEASE")]
    return b.Sample(b.Commands(path, meta, events))


def test_old_and_zero_excluded_before_comparing():
    pair = sample(), sample()
    for s in pair:
        s.add(page(digest=b.measure.ZERO), "a", set(), False)
        for _ in range(2):
            s.add(page(), "a", {page().digest}, False)
    r = b.classify(pair, False)
    assert (r["nonzero"], r["local"], r["A"], r["A_cross"], r["A_read"]) == (4, 2, 2, 1, 2)
    assert not r["whole"] and not r["partial"]


@pytest.mark.parametrize("later, ordered", [(12, 1), (13, 0)])
def test_read_after_own_io_is_not_always_after_both(later, ordered):
    left, right = sample(), sample("y", later, 20)
    left.add(page(), "a", set(), True)
    right.add(page(sector=24), "b", set(), True)
    row = b.classify([left, right], True)
    assert row["C"] == 2 and row["partial"] == row["partial_read"] == row["different_lba"] == 1
    assert row["partial_ordered"] == ordered and row["partial_tool_different"] == 1


def test_three_branches_do_not_pay_for_three_pairs():
    samples = [sample() for _ in range(3)]
    for s, fid in zip(samples, ("a", "a", "b")):
        s.add(page(), fid, set(), False)
    row = b.classify(samples, False)
    assert (row["B"], row["C"], row["D"]) == (2, 1, 0)
    assert row["whole"] == row["partial"] == row["whole_ordered"] == row["partial_ordered"] == 1
    assert row["different_lba"] is None


def test_missing_tail_is_unknown_and_unconverted_page_stays_buffered():
    pages = {0: page(initialized=0)}
    f = (7, 1)
    cut = SimpleNamespace(files={f: pages}, lengths={f: b.PAGE + 1}, unknown=set(), pending={},
                          written={f: 1}, success={f: 1})
    _, stats = b.observe(cut, set(), sample().commands)
    assert stats["file_unknown"] == 1 and not stats["buffered"]
    pages[1] = page(valid=1, initialized=0)
    _, stats = b.observe(cut, set(), sample().commands)
    assert stats["short_pages"] == stats["buffered"] == stats["conversion_pending"] == 1
    assert not stats["io"]


def test_unexpected_sealed_version_aborts():
    f = (7, 1)
    cut = SimpleNamespace(files={f: {0: page()}}, lengths={f: b.PAGE}, unknown=set(), pending={},
                          written={f: 1}, success={f: 1})
    with pytest.raises(ValueError, match="mismatch"):
        b.verify_frozen(cut, {(f, 0): (bytes(32), 2, "file")})


def test_verifier_read_survives_later_truncate_but_not_same_content_rewrite():
    from evaluation.checkpoint.probes.stream import RECORD
    from evaluation.checkpoint.probes.writers import WRITER

    def row(tag, off=0, size=0):
        return RECORD.pack(off, size, 1, 8, 0, ord(tag))

    def fingerprint(tag):
        d = page().digest
        return (d[:28] + ord("[").to_bytes(4, "little")
                + RECORD.pack(b.PAGE, b.PAGE, 1, 0, int.from_bytes(d[28:], "little"), ord("]"))
                + row(tag, 0, b.PAGE if tag == "w" else 16))

    write = fingerprint("w") + WRITER.pack(b"git", 1, b"dex.lock", ord("@")) + row("W", 0, b.PAGE)
    first = write + fingerprint("b") + row("Q", 16, b.PAGE) + row("K", 16, b.PAGE)
    read = row("R", 0, b.PAGE)
    for tail, seen in ((read + row("T"), True), (write + read, False)):
        end = (len(first) + len(tail)) // RECORD.size
        cut = b.FollowingCut(dict(start=0, end=end, missed=0, ops=[
            dict(start=0, end=10, kind="TOOL", index=0),
            dict(start=10, end=end, kind="VERIFY", index=1)]))
        data = first + tail
        cut.advance(data, 10, None)
        commands = b.Commands(dict(id="s", ops=[]),
                              dict(ops=[dict(end=10, event_id="e1"), dict(end=end, event_id="e2")]),
                              [dict(branch_id="s", kind="TOOL", start_ns=0, end_ns=1, event_id="e1"),
                               dict(branch_id="s", kind="VERIFY", start_ns=2, end_ns=3, event_id="e2")])
        earlier = b.observe(cut, set(), commands)[0]["io"]
        assert earlier.producers == {page().digest: "git-dex.lock"}
        cut.advance(data, end, earlier)
        assert bool(earlier.later) == seen and not earlier.survived
