"""Exercise the same packed format and absolute cursors as the guest probe."""
from importlib import import_module

import pytest

from evaluation.checkpoint.probes.stream import RECORD

reread = import_module("improvements.page-cache-ownership.scripts.demand").reread


def record(kind, off=0, size=1, extra=0, gen=3):
    return RECORD.pack(off, size, 7, gen, extra, ord(kind))


def metadata(length, *actions):
    return dict(start=100, end=100 + length, missed=0, ops=[
        dict(kind=kind, start=100 + left, end=100 + right) for kind, left, right in actions])


def test_application_demand_before_invalidation_and_sibling_independence():
    parents = {(7, 3, i) for i in range(10)}
    data = b"".join([
        record("R", 7 * 4096), record("w", 4095, 2),  # outside a command
        record("R", 0, 3 * 4096), record("R", 3 * 4096, extra=1),
        record("P", 4), record("F", 4), record("F", 5),
        record("W", 6 * 4096), record("R", 6 * 4096),
        record("R", 7 * 4096, gen=4), record("R", 8 * 4096 - 1, 2),
        record("R", 9 * 4096), record("T"), record("R", 9 * 4096)
    ])
    meta = metadata(14, ("TOOL", 2, 4), ("SCORE", 4, 7), ("VERIFY", 8, 10),
                    ("ARTIFACT", 10, 11), ("WAIT", 11, 12))
    assert reread(RECORD.iter_unpack(data), meta, parents) == {(7, 3, i) for i in (2, 5, 7, 8)}
    assert reread(RECORD.iter_unpack(record("F")), metadata(1, ("VERIFY", 0, 1)), parents) == {(7, 3, 0)}


@pytest.mark.parametrize("kind", "THXNV")
def test_file_invalidation_even_outside_commands(kind):
    data = record(kind, 8192) + record("R")
    assert not reread(RECORD.iter_unpack(data), metadata(2, ("TOOL", 1, 2)), {(7, 3, 0)})


def test_mapping_writes_follow_page_offsets_and_byte_lengths():
    data = record("A", 1, 4097, 10) + record("A", 0, 4096, 2) + record("R", 0, 4 * 4096)
    parents = {(7, 3, i) for i in range(4)}
    assert reread(RECORD.iter_unpack(data), metadata(3, ("TOOL", 2, 3)), parents) == {(7, 3, 0), (7, 3, 3)}


def test_incomplete_or_ambiguous_windows_fail():
    valid = metadata(1, ("TOOL", 0, 1))
    for bad in (dict(valid, missed=1), dict(valid, end=102), dict(valid, ops=valid["ops"] * 2)):
        with pytest.raises(ValueError):
            reread(RECORD.iter_unpack(record("R")), bad, {(7, 3, 0)})
