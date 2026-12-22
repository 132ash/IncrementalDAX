"""Small counterexamples independent of the retained private traces."""
from hashlib import sha256
from importlib import import_module

m = import_module("improvements.history-reuse.scripts.matches")
o = import_module("improvements.history-reuse.scripts.observations")


def file(n, tokens, tail=b"", fresh=None, gen=1):
    hashes = tuple(m.ZERO if i == 0 else i.to_bytes(32, "big") for i in tokens)
    size = len(tokens)*m.PAGE + len(tail)
    end = sha256(tail).digest() if tail else b""
    fid = sha256(size.to_bytes(8, "little") + b"".join(hashes) + end).digest()
    blocks = tuple(100*n + i for i in range(len(tokens)))
    positions = tuple((n << 54) + i for i in range(len(tokens)))
    return o.File((n, gen), size, fid, hashes, blocks, positions,
                  tuple(range(len(tokens))) if fresh is None else fresh, end)


def test_occurrences_are_not_unique_and_a_missing_parent_is_not_a_miss():
    f = file(7, [1, 0, 1, 3], fresh=(0, 1, 2))
    initial, _, _ = m.bounds(None, [f])
    assert initial == dict(files=1, pages=2, unique_pages=1)
    stats, _, _ = m.bounds([file(1, [1, 0, 1, 3])], [f])
    assert stats["same_lba"] == 0 and stats["whole"] == stats["anywhere"] == 2
    assert stats["unique_anywhere"] == stats["unique_whole"] == 1


def test_single_file_multi_file_and_displaced_matches_do_not_mix():
    f = file(7, [1, 2, 3, 4, 5])
    parent = [file(1, [1, 2, 6]), file(2, [4, 5, 3])]
    stats, _, opt = m.bounds(parent, [f])
    assert [stats[k] for k in ("whole", "best", "aligned", "anywhere")] == [0, 2, 3, 5]
    result = list(m.selectors(parent, [f], opt))
    assert result[-1]["hits"] == 2 and result[-1]["union"] == 3 and result[-1]["anywhere"] == 5


def test_equal_full_pages_with_a_different_tail_still_need_range_checks():
    tokens = list(range(1, 34))
    old = file(1, tokens, b"abc")
    f = file(2, [*tokens[:30], 100, 32, 33], b"abc")
    g = file(3, tokens, b"abd")
    stats, _, opt = m.bounds([old], [f, g])
    assert stats["whole"] == 0 and stats["near_files"] == 2
    row = list(m.selectors([old], [f, g], opt))[1]
    assert row["file_checks"] == 2 and row["range_checks"] == 4 and row["range_pass"] == 3
    assert row["leaf_checks"] == 18 and row["verify_bytes"] == 2*65*m.PAGE
    assert row["manifest_bytes"] == 2*row["distinct_bytes"]


def test_ambiguous_prefix_and_wrong_sample_keep_the_full_denominator():
    parent = [file(1, [1, 2]), file(2, [1, 3])]
    f = file(4, [1, 3])
    _, _, opt = m.bounds(parent, [f])
    whole, first, four, *_ = m.selectors(parent, [f], opt)
    assert whole["hits"] == four["hits"] == 2
    assert first["ambiguous"] == first["none"] == 1 and first["miss_none"] == 2
    # Candidate 0 gets two sample votes, both at wrong offsets. The second
    # candidate has a same-offset match but loses its only vote.
    f = file(3, [2, 1])
    parent = [file(1, [1, 2]), file(2, [2])]
    _, _, opt = m.bounds(parent, [f])
    row = list(m.selectors(parent, [f], opt))[-1]
    assert row["suboptimal"] == row["zero_hit"] == row["miss_choice"] == 1
    assert row["hits"] == 0 and row["anywhere"] == 2


def test_no_backing_continuity_across_slot_or_lba_change():
    f = file(1, [1]*32)
    g = file(2, [1]*32)
    g.positions = g.positions[:16] + tuple(v + (1 << 54) for v in g.positions[16:])
    f.blocks = f.blocks[:10] + tuple(v + 1 for v in f.blocks[10:])
    assert m.consecutive(f, g, range(32)) == [10, 6, 16]


def test_reader_and_writer_metadata_cannot_create_matches():
    previous = file(7, [1, 2], gen=1)
    current = file(7, [1, 3], gen=2)
    labels = {current.key: {0: (500, "new", "SCORE", "ld"), 1: (701, "new", "SCORE", "ld")}}
    stats, groups, _ = m.bounds([previous], [current], labels, {1})
    assert stats["same_inode"] == stats["anywhere_dax"] == 0
    assert stats["dax"] == stats["anywhere"] == 1
    assert {g["kind"]: g["best"] for g in groups} == {"new": 0, "unknown": 1}
