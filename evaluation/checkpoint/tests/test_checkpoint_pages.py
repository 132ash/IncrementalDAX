"""Tiny ext4 and RAM layers exercise the real source and LSMT decoders."""
from hashlib import sha256
import json
from struct import pack, pack_into

import pytest

from evaluation.checkpoint.pages import discard_counts, inspect
from evaluation.checkpoint.tests.test_ram import GIB, PAGE, ZERO, layer

BASE = 512 * PAGE
DATA = [bytes([i]) * PAGE for i in range(7)]
GUARD = b"\xa5" * PAGE


def disk(repo, layers):
    bundle = repo / "snapshots/test/idax"
    bundle.mkdir(parents=True)
    # One contiguous immutable source. Inode 1 maps the extent at block 3.
    raw = bytearray(3 * PAGE) + b"".join(DATA)
    pack_into("<I", raw, 1024 + 24, 2)
    pack_into("<I", raw, 1024 + 40, 16)
    pack_into("<H", raw, 1024 + 56, 0xef53)
    pack_into("<H", raw, 1024 + 88, 256)
    pack_into("<I", raw, PAGE + 8, 2)
    inode = 2 * PAGE
    pack_into("<H", raw, inode, 0x8000)
    pack_into("<I", raw, inode + 4, len(DATA) * PAGE)
    pack_into("<H", raw, inode + 26, 1)
    pack_into("<I", raw, inode + 32, 0x80000)
    pack_into("<I", raw, inode + 100, 9)
    pack_into("<4HI", raw, inode + 40, 0xf30a, 1, 4, 0, 0)
    pack_into("<IHHI", raw, inode + 52, 0, len(DATA), 0, 3)
    source = bundle / "body"
    source.write_bytes(raw)
    root = dict(level=1, entry=(1 << 62) | (1 << 54), nodes=[],
                sources=[None, dict(path=str(source), bytes=len(raw))])
    (bundle / "root.json").write_text(json.dumps(root))
    binding = dict(kind=0, slot=1, identity=[42, 72], offset=BASE, length=len(raw),
                   binding=5, generation=7)
    return bundle, dict(dax=dict(capture=dict(bindings=[binding])), ram_layers=layers)


def trace(index=1, pfn=1, flags=3, ordinal=0, *, err=0, body=None, sector=None, igen=9, epoch=1):
    return pack("<12Q32s", epoch, 1, igen, index * PAGE, pfn * PAGE, 5, 7,
                BASE + (3 + index) * PAGE, 8 * (3 + index) if sector is None else sector,
                flags, err, ordinal, sha256(DATA[index] if body is None else body).digest())


def test_original_body_explicit_zero_inherit_other_and_zero_payload(tmp_path):
    base = layer(tmp_path, DATA[1] + DATA[3], [(8, 8, 8), (24, 8, 16)])
    middle = layer(tmp_path, b"", [(8, 8, ZERO | 8)])
    delta = layer(tmp_path, DATA[1] + DATA[5] + DATA[0], [
        (8, 8, 8), (16, 8, ZERO | 16), (32, 8, 16), (40, 8, 24)])
    bundle, save = disk(tmp_path, [base, middle, delta])
    export = [(1, 2, False, False), (2, 3, True, True), (4, 6, False, True)]
    raw = (trace(1, 1, 3 | 128 | 256) + trace(2, 2, 31, 128)
           + trace(3, 3, 3, 256, sector=2**64-1) + trace(4, 4, 15, 384, err=110)
           + trace(0, 5, 3, 512))
    rows = inspect(bundle, save, export, raw, 128)
    assert all(r["source_match"] and r["source_sha256"] == r["original_sha256"] for r in rows)
    assert rows[0]["writeback_hint"] and rows[0]["before_sync"]
    assert rows[0]["ram_parent"] == "zero" and rows[0]["ram_discarded"] is False
    assert rows[1]["ram_discarded"] and rows[1]["acked"]
    assert rows[2]["sector"] is rows[2]["sector_match"] is None
    assert rows[2]["ram_record"] == "hole" and rows[2]["ram_parent_content"] == "target"
    assert rows[3]["sent"] and not rows[3]["acked"] and rows[3]["error"] == 110
    assert [r["ram_content"] for r in rows] == ["target", "zeros", "target", "other", "zeros"]
    assert [r["ram_export_bytes"] for r in rows] == [PAGE, 0, 0, PAGE, PAGE]
    assert [r["ram_target_bytes"] for r in rows] == [PAGE, 0, 0, 0, None]
    assert "gpa" not in json.dumps(rows)


@pytest.mark.parametrize("flags,data,ok", [(127, GUARD, True), (63, GUARD, False),
                                            (127, DATA[1], False)])
def test_guard_requires_durable_new_body_and_restored_verification(tmp_path, flags, data, ok):
    high = 3 * GIB // PAGE
    top = layer(tmp_path, data, [(high * 8, 8, 8)])
    bundle, save = disk(tmp_path, [top])
    row, = inspect(bundle, save, [(high, high + 1, False, True)],
                   trace(1, 4 * GIB // PAGE, flags), 1)
    assert row["sentinel_ok"] is ok and row["reused"]
    assert row["ram_content"] == ("sentinel" if data == GUARD else "target")


def test_unknown_source_and_digest_mismatch_are_distinct(tmp_path):
    top = layer(tmp_path, DATA[1], [(8, 8, 8)])
    bundle, save = disk(tmp_path, [top])
    raw = (trace(igen=8) + trace(ordinal=1, body=DATA[2])
           + trace(ordinal=2, sector=8) + trace(ordinal=3))
    rows = inspect(bundle, save, [(1, 2, False, False)], raw, 1)
    assert [r["source_match"] for r in rows] == [None, False, False, True]
    assert rows[2]["sector_match"] is False
    assert rows[3]["sampled_location_count"] == 4 and rows[3]["ram_target_bytes"] is None
    save["dax"]["capture"]["bindings"][0]["offset"] += PAGE
    row, = inspect(bundle, save, [(1, 2, False, False)], trace(), 1)
    assert row["source_match"] is False and row["source_sha256"] == row["original_sha256"]


def test_disagreeing_ranges_and_corrupt_ram_fail_closed(tmp_path):
    top = layer(tmp_path, DATA[1], [(8, 8, 8)])
    bundle, save = disk(tmp_path, [top])
    with pytest.raises(ValueError, match="disagrees"):
        inspect(bundle, save, [(1, 2, True, True)], trace(), 1)
    path, = (tmp_path / "managed-layers").iterdir()
    with path.open("r+b") as stream:
        stream.seek(PAGE)
        stream.write(b"!")
    with pytest.raises(ValueError, match="digest"):
        inspect(bundle, save, [], trace(), 1)


@pytest.mark.parametrize("raw", [trace()[:-1], trace() * 2, trace() + trace(ordinal=1, epoch=2),
                                 trace(flags=19), trace(flags=31, err=110), trace(flags=259),
                                 trace(pfn=3 * GIB // PAGE)])
def test_reject_malformed_guest_trace(tmp_path, raw):
    with pytest.raises(ValueError):
        inspect(tmp_path, {}, [], raw, 1)


def test_counter_abi(tmp_path):
    value = " ".join(map(str, range(21)))
    counts = discard_counts(value + "\n")
    assert [counts[k] for k in ("acked", "wait_ns", "peak_held", "samples", "lost")] == [4, 12, 15, 19, 20]
    for bad in (value + " 0", value[:-3], value.replace("0", "-1")):
        with pytest.raises(ValueError):
            discard_counts(bad)
    assert inspect(tmp_path, {}, [], b"", 128) == []
