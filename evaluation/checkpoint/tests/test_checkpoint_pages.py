"""Tiny ext4 and RAM layers exercise the real source and LSMT decoders."""
from hashlib import sha256
import json
from struct import pack, pack_into

import pytest

from evaluation.checkpoint import pages, ram

PAGE = 4096
GIB = 1 << 30
ZERO = 1 << 55
MAGIC = bytes.fromhex("4c534d5400010200657e63d29444084ca2d2c8ec4fcfae8a")

BASE = 512 * PAGE
DATA = [bytes([i]) * PAGE for i in range(7)]
GUARD = b"\xa5" * PAGE


def layer(repo, body, segments):
    directory = repo / "managed-layers"
    directory.mkdir(exist_ok=True)
    index = PAGE + len(body)
    data = bytearray(index + 2 * PAGE)
    data[PAGE:index] = body
    for pos, flags, start, count in ((0, 7, 0, 0), (index + PAGE, 6, index, 256)):
        pack_into("<24sIIQQQ", data, pos, MAGIC, 390, flags, start, count, 8 * GIB)
    for i in range(256):
        begin, length, physical = segments[i] if i < len(segments) else ((1 << 50) - 1, 0, 0)
        pack_into("<QQ", data, index + 16 * i, begin | length << 50, physical)
    digest = sha256(data).hexdigest()
    (directory / f"sha256_{digest}.overlaybd.commit").write_bytes(data)
    return dict(digest="sha256:" + digest, size=len(data))
def test_visible_parent_zero_and_exact_body_copies(tmp_path):
    target = sha256(b"data/0/64").digest() * 128
    old = sha256(b"data/2017/0").digest() * 128
    warm = sha256(b"warm/1/2").digest() * 128
    high = 3 * GIB // 512
    base = layer(tmp_path, old + target, [(16, 8, 8), (24, 8, 16)])
    parent = layer(tmp_path, b"", [(8, 8, ZERO | 8)])
    delta = layer(tmp_path, target * 2 + bytes(PAGE) + warm, [
        (8, 3, 8), (11, 5, 11), (24, 3, ZERO | 16), (27, 5, ZERO | 16),
        (48, 8, 16), (56, 8, 24), (high, 8, 32),
    ])
    gpas = [PAGE, 2 * PAGE, 3 * PAGE, 7 * PAGE] + [-1] * 38 + [4 * GIB]
    rows = ram.inspect(tmp_path, [base, parent, delta], gpas)
    assert len(rows) == 43
    assert rows[0]["ram_parent"] == "zero"
    assert rows[0]["ram_target_bytes"] == PAGE
    assert rows[0]["ram_copies"] == 2 and rows[0]["ram_other_copies"] == 1
    assert rows[1]["ram_record"] == "hole" and rows[1]["ram_content"] == "old"
    assert rows[1]["ram_parent"] == "payload" and rows[1]["ram_export_bytes"] == 0
    assert rows[2]["ram_record"] == "zero" and rows[2]["ram_content"] == "zeros"
    assert rows[2]["ram_parent_content"] == "other" and rows[2]["ram_export_bytes"] == 0
    assert rows[3]["ram_content"] == "zeros" and rows[3]["ram_export_bytes"] == PAGE
    assert rows[4]["ram_record"] == "unknown" and rows[4]["ram_other_copies"] is None
    assert rows[42]["ram_target_bytes"] == PAGE and rows[42]["ram_other_copies"] == 0


def test_compare_to_export_before_writer_retirement(tmp_path):
    folder = tmp_path / "firecracker-work/managed-snapshots/writer/1/mem_overlaybd"
    folder.mkdir(parents=True)
    path = folder / "ram-export.json"
    ranges = [dict(image_offset=PAGE, length=PAGE, zeroed=True, discarded=True),
              dict(image_offset=PAGE * 3, length=PAGE, zeroed=False, discarded=True)]
    info = dict(memory_size=8 * GIB, zeroed_enabled=True, ranges=ranges,
                detected_zero_pages=1, zero_pages=1)
    path.write_text(json.dumps(info))
    published = ram.capture(tmp_path, "writer")
    base = layer(tmp_path, bytes(PAGE), [(8, 8, 8)])
    delta = layer(tmp_path, b"X" * PAGE, [(8, 8, ZERO | 8), (24, 8, 8)])
    gpas = [PAGE, 2 * PAGE, 3 * PAGE] + [-1] * 40
    rows = ram.inspect(tmp_path, [base, delta], gpas, export=published)
    assert [row["ram_range"] for row in rows[:3]] == ["zero", "hole", "payload"]
    assert rows[2]["ram_discarded"] and rows[2]["ram_target_bytes"] == 0
    with pytest.raises(ValueError, match="disagrees"):
        ram.inspect(tmp_path, [base, delta], gpas, export=[])
    ranges[1]["image_offset"] = PAGE
    path.write_text(json.dumps(info))
    with pytest.raises(ValueError, match="invalid writer"):
        ram.capture(tmp_path, "writer")


@pytest.mark.parametrize("bad", [[1], [3 * GIB], [9 * GIB], [PAGE, PAGE], [-2], [True]])
def test_reject_mmio_aliases_and_unaligned_samples(tmp_path, bad):
    with pytest.raises(ValueError):
        ram.inspect(tmp_path, [{}, {}], bad + [-1] * (43 - len(bad)))


@pytest.mark.parametrize("segments", [
    [(0, 7, ZERO)], [(0, 8, 8), (3, 8, ZERO)], [(0, 8, 16)], [(0, 8, (1 << 56) | 8)],
])
def test_reject_truncated_overlapping_or_foreign_entries(tmp_path, segments):
    bad = layer(tmp_path, bytes(PAGE), segments)
    with pytest.raises(ValueError):
        ram.inspect(tmp_path, [bad, bad], [-1] * 43)


def test_check_digest_and_extent_of_ancestors(tmp_path):
    item = layer(tmp_path, bytes(PAGE), [(8, 8, 8)])
    gpas = [-1] * 43
    with pytest.raises(ValueError, match="size"):
        ram.inspect(tmp_path, [dict(item, size=2 * PAGE), item], gpas)
    path, = (tmp_path / "managed-layers").iterdir()
    with path.open("r+b") as f:
        f.seek(PAGE)
        f.write(b"x")
    with pytest.raises(ValueError, match="digest"):
        ram.inspect(tmp_path, [item, item], gpas)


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
    rows = pages.inspect(bundle, save, export, raw, 128)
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
    row, = pages.inspect(bundle, save, [(high, high + 1, False, True)],
                   trace(1, 4 * GIB // PAGE, flags), 1)
    assert row["sentinel_ok"] is ok and row["reused"]
    assert row["ram_content"] == ("sentinel" if data == GUARD else "target")


def test_unknown_source_and_digest_mismatch_are_distinct(tmp_path):
    top = layer(tmp_path, DATA[1], [(8, 8, 8)])
    bundle, save = disk(tmp_path, [top])
    raw = (trace(igen=8) + trace(ordinal=1, body=DATA[2])
           + trace(ordinal=2, sector=8) + trace(ordinal=3))
    rows = pages.inspect(bundle, save, [(1, 2, False, False)], raw, 1)
    assert [r["source_match"] for r in rows] == [None, False, False, True]
    assert rows[2]["sector_match"] is False
    assert rows[3]["sampled_location_count"] == 4 and rows[3]["ram_target_bytes"] is None
    save["dax"]["capture"]["bindings"][0]["offset"] += PAGE
    row, = pages.inspect(bundle, save, [(1, 2, False, False)], trace(), 1)
    assert row["source_match"] is False and row["source_sha256"] == row["original_sha256"]


def test_disagreeing_ranges_and_corrupt_ram_fail_closed(tmp_path):
    top = layer(tmp_path, DATA[1], [(8, 8, 8)])
    bundle, save = disk(tmp_path, [top])
    with pytest.raises(ValueError, match="disagrees"):
        pages.inspect(bundle, save, [(1, 2, True, True)], trace(), 1)
    path, = (tmp_path / "managed-layers").iterdir()
    with path.open("r+b") as stream:
        stream.seek(PAGE)
        stream.write(b"!")
    with pytest.raises(ValueError, match="digest"):
        pages.inspect(bundle, save, [], trace(), 1)


@pytest.mark.parametrize("raw", [trace()[:-1], trace() * 2, trace() + trace(ordinal=1, epoch=2),
                                 trace(flags=19), trace(flags=31, err=110), trace(flags=259),
                                 trace(pfn=3 * GIB // PAGE)])
def test_reject_malformed_guest_trace(tmp_path, raw):
    with pytest.raises(ValueError):
        pages.inspect(tmp_path, {}, [], raw, 1)


def test_counter_abi(tmp_path):
    value = " ".join(map(str, range(21)))
    counts = pages.discard_counts(value + "\n")
    assert [counts[k] for k in ("acked", "wait_ns", "peak_held", "samples", "lost")] == [4, 12, 15, 19, 20]
    for bad in (value + " 0", value[:-3], value.replace("0", "-1")):
        with pytest.raises(ValueError):
            pages.discard_counts(bad)
    assert pages.inspect(tmp_path, {}, [], b"", 128) == []
