"""Do not confuse per-branch attribution with simultaneous removable copies."""
from importlib import import_module
from struct import pack

import pytest

from evaluation.checkpoint.probes.stream import PAGE, PRESENT, RECORD
from evaluation.checkpoint.probes.writers import Version, WRITER

o = import_module("improvements.post-fork-sharing.scripts.opportunity")


def test_classification_allows_other_files_and_collapses_local_occurrences():
    a, b = o.Snapshot(), o.Snapshot()
    a.files = {(1, 1): "x", (2, 1): "y"}
    b.files = {(4, 2): "y"}
    a.pages = {(1, 1, 0): ("old", 1, 0), (1, 1, 1): ("whole", 2, 1),
               (2, 1, 3): ("whole", 3, 2), (1, 1, 2): ("part", 4, 3),
               (1, 1, 3): ("private", 5, 4)}
    b.pages = {(4, 2, 3): ("whole", 7, 1), (4, 2, 4): ("part", 8, 2)}
    a.old = {"old"}
    a.novel = {"whole", "part", "private"}
    b.novel = {"whole", "part"}
    assert a.classify(b) == dict(A={"old"}, B={"whole"}, C={"part"}, D={"private"})
    a.frames = {"part": 8, "whole": 9}
    b.frames = {"part": 8, "whole": 10}
    a.completed = {"whole"}
    a.read = {"whole", "part"}
    b.read = {"part"}
    for s in (a, b):
        s.actors = dict.fromkeys(s.old | s.novel, o.UNKNOWN)
    _, (old, whole, part) = o.report({"a": a, "b": b}, [dict(branches="a b", wave=1, whole=1, partial=1)],
        [dict(branch="a", old=1, nonzero=5, local=1), dict(branch="b", old=0, nonzero=2, local=0)])
    assert old["copies"] == 0
    assert whole["resident_one_completed"] == 1 and whole["resident_both_completed"] == 0
    assert whole["successor_read_either"] == 1 and whole["successor_read_both"] == 0
    assert part["resident_both"] == 0 and part["successor_read_both"] == 1


def test_require_unchanged_full_frame_and_correct_completed_sector():
    snap = o.Snapshot()
    def page(**changes):
        return Version(**(dict(spans=[(0, PAGE)], actor=("SCORE", 7, b"rustc", 3, b"part.bin"),
                         version=1, success=2, bio=3, sector=8, first_issue=4, issue=4,
                         completed=5, pfn=1, read=8) | changes))
    pages = [page(census=10, state=256), page(removed=6), page(sector=16), page(completed=10),
             page(mixed=True), page(spans=[(0, PAGE-1)]), page(removed=9, census=10, state=256)]
    snap.pages = {i: (i, 1, 0) for i in range(len(pages))}
    o.attribute(snap, dict(enumerate(pages)), dict(start=5, end=7), [pack("<QQ", 0, PRESENT | 27)] * 2)
    assert snap.actors[2] == snap.actors[4] == o.UNKNOWN
    assert set(snap.frames) == {0, 3, 6}
    assert snap.completed == {0, 6}
    assert snap.survived == {0}
    assert 3 in snap.before_save and 3 not in snap.after_io


def test_exclude_wrong_generation_and_speculative_dax_and_inter_command_writes():
    def row(gen, mode):
        return RECORD.pack(2 * PAGE, PAGE, 3, gen, mode, ord("D"))
    write = WRITER.pack(b"ld", 30, b"", ord("@")) + RECORD.pack(0, 8, 1, 2, 0, ord("W"))
    data = write + row(6, 3) + row(7, 1) + write + row(6, 2)
    binding = dict(binding=3, generation=6, offset=PAGE, length=2 * PAGE)
    m = dict(start=1, ops=[dict(start=3, end=7, kind="SCORE")])
    assert o.scan(m, data, binding) == ({"SCORE": 8}, set())
    m["ops"][0]["end"] += 1
    assert o.scan(m, data, binding) == ({"SCORE": 8}, {1})
    m["ops"][0]["start"] = 6
    with pytest.raises(ValueError, match="unpaired"):
        o.scan(m, data, binding)


def test_old_file_match_and_retained_block_are_independent():
    contents = o.Contents(["child"])
    contents.file_ids["parent"].add("parent-file")
    # Blocks 6 and 7 have matching data but no changed file extent.
    table = {1: b"a", 2: b"b", 3: b"b", 4: b"c", 5: b"c", 6: b"meta", 7: b"meta"}
    visit = contents(dict(id="child", parent="parent"), {(10, 11, 12)}, table,
                     set(table.values()), {1: 9, 2: 8, 4: 7, 6: 6},
                     dict(blocks=8, per_group=8, groups=["20"]))
    visit((4, 1), "parent-file", {0: 1}, {1})
    visit((5, 1), "other", {0: 2, 1: 4, 2: 5}, {2, 4})
    snap = contents.saved["child"]
    assert snap.whole_old == {b"a"}
    assert snap.indexed == {b"b", b"c"}
    assert snap.free_only == {b"b"} and snap.allocated == {b"c"}
    assert snap.inherited == {b"c"}
