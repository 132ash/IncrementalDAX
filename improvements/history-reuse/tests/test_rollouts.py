"""Logical source matches and independent checks on archived trajectory cuts."""
from base64 import b64encode
from importlib import import_module

import pytest

r = import_module("improvements.history-reuse.scripts.rollouts")
A = b"a" * r.PAGE
B = b"b" * r.PAGE
C = b"c" * r.PAGE


def compare(before, data, calls=None, **others):
    if calls is None:
        calls = [("write", len(data), 1, 2)]
    return r.compare("role", {"src": data}, {("role", "src"): calls}, dict(src=before, **others))


def test_same_shifted_and_other_aligned_are_disjoint():
    data = A + B + C + C + bytes(r.PAGE) + b"end"
    row = compare(A + b"!" + B + C, data, other=C)
    assert (row["nonzero"], row["zero"], row["unique"], row["tail_bytes"]) == (4, 1, 3, 3)
    assert (row["same"], row["other_aligned"], row["shifted"], row["absent"]) == (1, 2, 1, 0)
    assert row["shift_bytes"] == "-1"
    assert compare(A + b"1", A + b"2")["whole"] == 0


def test_inherited_files_and_partial_writes_are_not_new_full_writes():
    row = compare(A, A, [])
    assert (row["inherited_full"], row["nonzero"]) == (1, 0)
    with pytest.raises(ValueError, match="changed without"):
        compare(A, B, [])
    with pytest.raises(ValueError, match="partial last"):
        compare(A, B, [("write", 9, 1, 2)])


def test_read_must_precede_the_only_write_in_its_command():
    read = ("read", len(A), 5, 6)
    write = ("write", len(A), 5, 6)
    assert compare(A, A, [read, write])["read_then_one_write"] == 1
    for calls in ([write, read], [read, write, write], [("read", len(A), 3, 4), write]):
        assert compare(A, A, calls)["read_then_one_write"] == 0


def test_sphinx_literal_edits_never_execute_the_command():
    script = (b"python - <<'EOF'\nraise RuntimeError()\ns=s.replace('x','y')\n"
              b"anchor='z'\nadded=anchor+'1'\ns=s.replace(anchor,added,1)\nEOF")
    command = "printf '%s' '" + b64encode(script).decode() + "'"
    assert r.sphinx_edit(b"xz", command) == b"yz1"
    with pytest.raises(ValueError, match="ambiguous"):
        r.sphinx_edit(b"xxz", command)


def test_additional_inspection_prefix_cannot_change_the_assumed_source():
    snap = dict(name="early_1-3", parent_slot=1, start_ns=3, end_ns=4)
    group = dict(snapshot=snap["name"], children=[dict(role="early_2", slot=2)], start_ns=4, end_ns=6)
    manifest = dict(task="prettier-6604", rollouts={"early_1": ["a", "b", "inspect", "edit"]})
    replay = dict(snapshots=[snap], restore_groups=[group])
    actions = {("early_1", "inspect", "001"): dict(slot=1, end_ns=2),
               ("early_1", "edit", "001"): dict(slot=1, start_ns=7),
               ("early_2", "edit", "001"): dict(slot=2, start_ns=7)}
    events = {("early_1", "src"): [("write", len(B), 1, 2)]}
    with pytest.raises(ValueError, match="inspect changed"):
        r.check_forks(manifest, replay, actions, events, {"src": A})
    group["end_ns"] = 8
    with pytest.raises(ValueError, match="restore order"):
        r.check_forks(manifest, replay, actions, events, {"src": A})
