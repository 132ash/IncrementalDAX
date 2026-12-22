"""Small accounting examples, no VM or private evidence needed."""
from importlib import import_module
from itertools import permutations

import pytest

m = import_module("improvements.post-fork-sharing.scripts.measure")


def test_local_and_old_content_are_removed_before_comparing():
    table = {1: m.ZERO, 2: "old", 3: "old", 4: "ancient", 5: "a", 6: "b"}
    stats, files, positions = m.split([("f", list(table))], table, {"old"}, {"old", "ancient"})
    assert stats == dict(full=6, zero=1, nonzero=5, local=1, old=2, earlier_only=1, novel=2)
    assert files == {"f": {"a", "b"}}
    assert positions == {5: "a", 6: "b"}


def test_tail_changes_only_file_equality_and_location_is_independent():
    layout = dict(blocks=8, per_group=8, groups=["ff"],
                  files=[[1, 1, m.PAGE * 2 + 1, [[0, 3, 1]]]])
    table = {1: b"a"*32, 2: b"b"*32, 3: b"c"*32}
    left, right = [m.split(m.files(layout, t*32, table, set(table)), table, set(), set())
                   for t in (b"a", b"b")]
    assert left[0]["full"] == 2
    assert m.compare([left[1], right[1]], [left[2], {1: table[1], 4: table[2]}]) == dict(
        whole=0, partial=2, different_lba=1, cross=2, keep=2)
    with pytest.raises(ValueError, match="tail count"):
        list(m.files(layout, b"", table, set(table)))


def test_four_roots_pay_for_one_copy_regardless_of_order():
    # X and Y are joined through the third branch, while Z needs page matching.
    for roots in permutations([{"X": {1}}, {"Y": {1}}, {"X": {1}, "Y": {1}}, {"Z": {1}}]):
        assert m.compare(roots, [{0: 1}] * 4) == dict(
            whole=2, partial=1, different_lba=None, cross=3, keep=1)
