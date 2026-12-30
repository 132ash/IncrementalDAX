"""Separate guest demand, simultaneous frames and cgroup memory-time."""

from importlib import import_module
from types import SimpleNamespace

import pytest

from evaluation.checkpoint.probes.stream import PAGE, RECORD

memory = import_module("evaluation.test1-e2e.c4.scripts.memory")
sharing = import_module("evaluation.test1-e2e.c4.scripts.sharing")


def test_component_integrals_do_not_double_count_file_mapped():
    series = []
    for t in (0, 2):
        stat = dict.fromkeys(memory.FIELDS, 0)
        stat.update(anon=t * memory.MIB, file=memory.MIB, file_mapped=memory.MIB)
        series.append(dict(monotonic_ns=int(t * 1e9), memory_current=(t + 1) * memory.MIB, memory_stat=stat))
    a, b = memory.components(series, 0, dict(first=0, second=10**9, end=2 * 10**9))
    assert (a["avg_mib"], b["avg_mib"]) == (1.5, 2.5)
    assert a["residual_mib"] == 0 and b["sampled_max_mib"] is None


def test_less_memory_but_longer_duration():
    def row(seconds, mib):
        return dict(
            phase="tool",
            variant="D",
            gib_s=mib * seconds / 1024,
            seconds=seconds,
            avg_mib=mib,
            anon_mib=mib,
            file_mib=0,
            kernel_mib=0,
            residual_mib=0,
        )

    parts = memory.difference(row(1, 1024), row(3, 512))
    assert parts["saved_gib_s"] == -0.5
    assert parts["mean_effect_gib_s"] == 1 and parts["duration_effect_gib_s"] == -1.5


def test_cp_needs_positive_contiguous_bytes_and_excludes_the_tail():
    def event(k, pos, n, removed=0):
        return RECORD.pack(pos, n, 1, 2, removed, ord(k))

    raw = event("C", 0, 1, 1) + event("M", 0, 1 << 14, 1) + event("S", 0, PAGE - 1, 1) + event("S", PAGE - 1, 2)
    op = dict(cp_start=0, cp_end=4)
    ready, cow, counts = sharing.splices(raw, op, {(1, 2): PAGE + 1})
    assert ready == {(1, 2, 0): 4} and cow == set(ready)
    assert counts["files"] == 1 and counts["bytes"] == PAGE + 1
    with pytest.raises(ValueError, match="non-contiguous"):
        sharing.splices(raw[: -RECORD.size] + event("S", PAGE, 1), op, {(1, 2): PAGE + 1})


def test_nested_shard_ancestry_and_cycles():
    tree = dict(x="layer", layer=sharing.SHARDS)
    assert sharing.category("x", tree) == "shards"
    with pytest.raises(ValueError, match="cyclic"):
        sharing.category("x", dict(x="x"))


def test_page_must_be_ready_and_stable_through_both_rounds(monkeypatch):
    changes = iter([set(), {"moved"}])
    reader = SimpleNamespace(
        ops=[dict(feedback_ns=100)],
        changed=set(),
        advance=lambda end: next(changes),
        cache=SimpleNamespace(resident={"ok": 1}, born={"ok": "refill"}),
        live={n: (n, n) for n in ("lost", "ok")},
        status={"ok": "cleared"},
    )
    shot = dict(progress=0, window_ns=[5, 9], start=2, end=7)
    monkeypatch.setattr(sharing, "stable_frame", lambda ram, pfn: pfn + 10)
    row = sharing.capture(
        reader, shot, [], {}, {"ok": 3, "lost": 4, "late": 6, "moved": 1}, set(), 4, set(), {"lost": 5}
    )
    assert row[:3] == (3, {"ok": 11}, {"ok"})


def test_dedup_does_not_count_the_backing_or_unknown_frames_as_savings():
    def sample(frames, cleared):
        return {
            name: (1, {"v": frame} if frame else {}, {"v"} if cleared else set(), set(), {"v": 9})
            for name, frame in zip(sharing.READERS, frames, strict=True)
        }

    results = {
        v: sharing.physical(sample(fs, v == "D"), ["v"])
        for v, fs in zip("SDI", ((3, 3, 7), (1, 2, 3), (7, 8, None)), strict=True)
    }
    assert results["S"][0]["shared"] == results["S"][0]["source_extra"] == 1
    assert results["D"][0]["cleared_duplicates"] == 1
    triple, siblings, after, converted, both = sharing.matched({v: {"t": row[1]} for v, row in results.items()})
    assert triple["unknown"] == 1 and triple["D_minus_I_mib"] is None
    assert after["paired"] == 1 and after["D_minus_I_mib"] == 0
    assert siblings["S_minus_I_mib"] == -1 / 256
    assert converted["paired"] == both["paired"] == 0
    pair, *_ = sharing.matched({v: {"t": results[v][1]} for v in "DI"})
    assert pair["paired"] == 0 and pair["S_extra_mib"] is None


def test_only_common_deletions_before_parent_resume_are_inherited(tmp_path):
    import json

    shared = RECORD.pack(0, 1, 1, 2, 3, ord("-"))
    post = RECORD.pack(1, 1, 1, 2, 4, ord("-"))
    events = []
    for child in ("a", "b", "c"):
        events.append(dict(kind="FORK", branch_id=child, parent_branch_id="parent"))
        (tmp_path / (child + ".json")).write_text(json.dumps(dict(start=1, ops=[dict(start=3)])))
        (tmp_path / (child + ".events")).write_bytes(shared + (post if child != "c" else shared))
    cache = SimpleNamespace(resident={(1, 2, 0): 3, (1, 2, 1): 4})
    cut = SimpleNamespace(cursor=1, cache=cache)
    assert sharing.inherited_removals(tmp_path, events, "parent", cut, dict(start=1), shared + post) == (
        1, {(1, 2, 0)}
    )


def test_two_arm_count_excludes_unmatched_third_system_only_when_requested():
    evidence = {"S": {"a": bytes([0])}, "D": {"a": bytes([3 | 8 | 16])}, "I": {"a": bytes([3 | 8 | 32])}}
    full, *_ = sharing.matched(evidence)
    assert full["unknown"] == 1 and full["D_minus_I_mib"] is None
    pair = list(sharing.matched({v: evidence[v] for v in "DI"}))
    assert pair[0]["paired"] == 1 and pair[0]["D_extra_mib"] == 2/256
    assert pair[-1]["readers"] == "both" and pair[-1]["I_extra_mib"] == 1/256
