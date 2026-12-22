"""Offline reconciliation of file-level first writes and real block mutations."""
from hashlib import sha256
from importlib import import_module
from struct import pack_into
from types import SimpleNamespace
from uuid import uuid4

import pytest

first = import_module("improvements.version-reclamation.scripts.first_write")


def test_sealed_trace_order_and_receipt_validation(tmp_path):
    data = b"W,8,16\nD,8,8\nF,0,0\nA,8,8\nW,16,8\nW,24,1\n"
    path = tmp_path / "s.discard"
    path.write_bytes(data)
    io = dict(discard_trace=True, trace_errors=0, discard_errors=0, discards=1,
              discard_bytes=4096, writes=4, write_bytes=33 * 512, fuas=1, flushes=1, trace_rows=6)
    event = dict(snapshot_id="s", mutation_trace=dict(discard=sha256(data).hexdigest()),
                 dax=dict(capture=dict(native_io=io)))
    history = first.history(first.mutations(tmp_path, event), 16384)
    assert history[1].before == "discard_zero" and history[2].before == "private"
    assert history[3].partial and history[1].writes == 2
    io["trace_rows"] -= 1
    with pytest.raises(ValueError, match="counters"):
        list(first.mutations(tmp_path, event))
    path.write_bytes(data.rstrip())
    with pytest.raises(ValueError, match="changed"):
        list(first.mutations(tmp_path, event))


def test_parent_hole_zero_base_and_mixed_sectors(tmp_path):
    node = bytearray(8192)
    base, delta, zero = 1 << 62, (1 << 62) + (1 << 54), 3 << 62
    pack_into("<32Q", node, 4096, *([base] * 8 + [delta] * 8 + [zero] * 8 + [zero] * 7 + [delta]))
    generation = uuid4()
    pack_into("<8sQ16sQ", node, 0, b"IDAXBLK1", 1, generation.bytes, 1)
    (tmp_path / f"{generation}.nodes").write_bytes(node)
    root = dict(version=1, image_bytes=5 * 4096, level=1, entry=(2 << 62) + 1,
                nodes=[dict(generation=str(generation), bytes=len(node))], node_counts=[1],
                sources=[dict(bytes=4096), dict(identity=[1, 2], generation="s", bytes=8192)],
                source_sectors=[8, 9])
    lookup = first.prior_kind(root, tmp_path)
    assert [lookup(block) for block in range(5)] == ["base", "incremental", "zero", "mixed", "hole"]


def test_first_version_needs_exact_completion_and_a_new_allocation():
    page = first.FirstPage()
    page.write(2, 0, 66, 3)
    page.write(3, 66, 4096 - 66, 3)
    assert page.size == 4096 and page.initial_bytes == 66
    page.mapping = page.sector = 8
    page.allocated, page.bio, page.first_issue, page.issue, page.completed = 4, 5, 6, 6, 7
    cut = SimpleNamespace(last_alloc={1: 4}, last_write={1: 7})
    host = first.history([("W", 8, 8), ("D", 8, 8), ("W", 8, 8)], 8192)
    assert first.previous(page, 1, cut, {1: [1, 7]}, host) == "discard_zero"
    assert first.previous(page, 1, cut, {1: [7]}, host) == "unknown"
    assert first.previous(page, 1, cut, {1: [5, 7]}, host) == "unknown"
    page.prior_io = (1, 2, 3, 4)
    assert first.previous(page, 1, cut, {1: [1, 7]}, host) == "unknown"


def test_parent_choices_use_equal_capacity_and_no_future_writes():
    capacity = first.groups.CAPACITY
    parent = SimpleNamespace(index={i: ((1, 2, "s"), i * 4096) for i in range(capacity * 2 + 1)},
                             files={(4, 8): (capacity * 4096, [(0, capacity, capacity)])},
                             allocated=lambda _: True)
    heat = {i: first.History(writes=1, last_write=i + 1) for i in parent.index}
    choices = first.policies(parent, heat)
    assert choices["lba"] == choices["stream"]
    assert choices["lba"][0] == set(range(capacity))
    assert choices["file"][0] == set(range(capacity, capacity * 2))
    assert choices["heat"][0] == set(range(capacity + 1, capacity * 2 + 1))
    heat[1].last_discard = capacity * 4
    with pytest.raises(ValueError, match="unaccounted"):
        first.policies(parent, heat)
