"""Regression cases for a causal search and a pre-bio version that did not survive."""
from importlib import import_module

import pytest

from evaluation.checkpoint.probes.stream import PAGE
from evaluation.checkpoint.probes.writers import RECORD, WRITER

t = import_module("improvements.history-reuse.scripts.timeline")
p = import_module("improvements.history-reuse.scripts.prefix")
o = import_module("improvements.history-reuse.scripts.observations")


def digest(n):
    return n.to_bytes(8, "big") + bytes(24)


def parent(n, *keys):
    return o.File((n, 1), PAGE * len(keys), b"", tuple(map(digest, keys)),
                  tuple(range(n*100, n*100 + len(keys))), (), (), b"")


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


def test_no_future_vote_no_credit_after_rewrite_and_no_cross_epoch_hint():
    trials = p.Trials([parent(1, 1, 64, 2)], 1000)
    f = (2, 1)
    # The first digest could match, but the qualifying sample hasn't arrived.
    trials.write(f, 0, 1, digest(1))
    assert trials.submit(f, 0, 12, digest(1))[1:4] == ("none",)*3
    trials.write(f, 1, 2, digest(64))
    trials.write(f, 1, 3, digest(33))
    assert trials.submit(f, 1, 13, digest(33))[:2] == (0, "miss")
    trials.write(f, 2, 4, digest(2))
    trials.reset(f)
    assert trials.submit(f, 2, 14, digest(2))[:2] == (0, "none")
    assert trials.results()["file_w"]["revoked"] == 2


def test_budget_includes_failed_queries_and_cached_pages_have_no_free_first_load():
    index = p.Index([parent(1, 64), parent(2, 128)], False)
    budget = 2*p.ENTRY
    search = p.Search(index, budget, retain=True)
    assert search.probe(1, digest(64)) == "hit"
    assert search.probe(1, digest(128)) == "miss"
    search.close(1)
    assert search.probe(2, digest(128)) == "none"
    assert search.probe(3, digest(64)) == "hit"
    r = search.finish()
    assert r["manifest_bytes"] == r["peak_manifest_bytes"] == budget
    assert (r["queries"], r["no_hit"], r["over_budget"], r["cached"]) == (3, 1, 1, 1)


def test_neighbor_is_causal_and_charged(monkeypatch):
    monkeypatch.setattr(p, "WIDTH", 2)
    index = p.Index([parent(1, 1, 64, 2, 3)], True)
    search = p.Search(index, 4*p.ENTRY)
    assert search.probe(0, digest(64), 10) == "hit"
    assert search.probe(0, digest(2), 11) == "hit"
    r = search.finish()
    assert r["neighbors"] == 1 and r["manifest_bytes"] == 4*p.ENTRY


def test_missing_or_changed_b_revokes_the_hint_and_charges_for_rechecking():
    trials = p.Trials([parent(1, 64)], 1000)
    for i, value in enumerate((None, digest(2))):
        trials.write(1, i, i+1, digest(64))
        assert trials.submit(1, i, 10+i, value)[0] == 0
    row = trials.results()["file_w"]
    assert row["changed"] == row["hint_checks"] == 2
    assert row["rows_scanned"] == 1


def test_disjoint_batches_costs_and_occurrence_balances():
    tables = import_module("improvements.history-reuse.scripts.writeback").ARCHIVE.parent / "results"

    def rows(table):
        return [{k: int(v) if v.isdigit() else v for k, v in r.items()}
                for r in o.read_csv(tables / (table + ".csv"))]

    def key(r):
        return r["batch"], r["parent"], r["branch"]

    traffic = {key(r): r for r in rows("traffic")}
    assert len(traffic) == 8
    for k, c in traffic.items():
        first, later = [r for r in rows("timeline") if key(r) == k]
        assert first["b"] + later["b"] == c["b"] == c["paired"]
        assert c["Q_pages"] - c["J_pages"] == c["K_pages"] == c["distinct_lba"] + c["repeat_lba"]
        for r in (first, later):
            assert r["b"] == r["no_w"] + r["partial"] + r["one"] + r["assembled"]
            assert r["byte_verified"] == r["referenced"] == ""
        seal, = [r for r in rows("seals") if key(r) == k]
        assert seal["traced_hit"] + seal["untraced_hit"] == seal["anywhere"]
        assert seal["first_full_fresh_lba"] <= seal["first_full_hit"] <= seal["first_hit"]
        trials = [r for r in rows("budget") if key(r) == k]
        if k[0] == "writers":
            assert not trials and first["valid_b"] == later["anywhere"] == ""
            a, = [r for r in rows("aliases") if key(r) == k]
            assert a["min_aliases"] + a["max_new_offsets"] == seal["anywhere"]
            continue
        assert len(trials) == 6 and len({(r["index_bytes"], r["budget"]) for r in trials}) == 1
        for r in trials:
            assert r["possible"] == first["anywhere"] + later["anywhere"]
            assert r["possible"] == r["hits"] + r["no_choice"] + r["wrong"] + r["unavailable"]
            assert r["hits"] + r["fallback"] == c["b"]
            assert r["sealed"] <= r["strict"] <= r["first"] <= r["hits"]
            assert r["manifest_bytes"] <= r["budget"]
            assert r["host_hits"] == r["saved_bytes"] == ""
            if r["mode"] == "file_w":
                assert r["hint_checks"] + r["probes"] == c["w"] + c["b"]
                assert r["early_strict"] <= first["hint_before_M"]
            else:
                assert r["probes"] == (c["Q_pages"] if r["mode"] == "block_Q" else c["b"])
