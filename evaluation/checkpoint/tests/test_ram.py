"""Synthetic 8 GiB LSMT descriptors, with a few actual data pages."""

from hashlib import sha256
import json
from struct import pack_into

import pytest

from evaluation.checkpoint.ram import capture, inspect

PAGE = 4096
GIB = 1 << 30
ZERO = 1 << 55
MAGIC = bytes.fromhex("4c534d5400010200657e63d29444084ca2d2c8ec4fcfae8a")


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
    rows = inspect(tmp_path, [base, parent, delta], gpas)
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
    published = capture(tmp_path, "writer")
    base = layer(tmp_path, bytes(PAGE), [(8, 8, 8)])
    delta = layer(tmp_path, b"X" * PAGE, [(8, 8, ZERO | 8), (24, 8, 8)])
    gpas = [PAGE, 2 * PAGE, 3 * PAGE] + [-1] * 40
    rows = inspect(tmp_path, [base, delta], gpas, export=published)
    assert [row["ram_range"] for row in rows[:3]] == ["zero", "hole", "payload"]
    assert rows[2]["ram_discarded"] and rows[2]["ram_target_bytes"] == 0
    with pytest.raises(ValueError, match="disagrees"):
        inspect(tmp_path, [base, delta], gpas, export=[])
    ranges[1]["image_offset"] = PAGE
    path.write_text(json.dumps(info))
    with pytest.raises(ValueError, match="invalid writer"):
        capture(tmp_path, "writer")


@pytest.mark.parametrize("bad", [[1], [3 * GIB], [9 * GIB], [PAGE, PAGE], [-2], [True]])
def test_reject_mmio_aliases_and_unaligned_samples(tmp_path, bad):
    with pytest.raises(ValueError):
        inspect(tmp_path, [{}, {}], bad + [-1] * (43 - len(bad)))


@pytest.mark.parametrize("segments", [
    [(0, 7, ZERO)], [(0, 8, 8), (3, 8, ZERO)], [(0, 8, 16)], [(0, 8, (1 << 56) | 8)],
])
def test_reject_truncated_overlapping_or_foreign_entries(tmp_path, segments):
    bad = layer(tmp_path, bytes(PAGE), segments)
    with pytest.raises(ValueError):
        inspect(tmp_path, [bad, bad], [-1] * 43)


def test_check_digest_and_extent_of_ancestors(tmp_path):
    item = layer(tmp_path, bytes(PAGE), [(8, 8, 8)])
    gpas = [-1] * 43
    with pytest.raises(ValueError, match="size"):
        inspect(tmp_path, [dict(item, size=2 * PAGE), item], gpas)
    path, = (tmp_path / "managed-layers").iterdir()
    with path.open("r+b") as f:
        f.seek(PAGE)
        f.write(b"x")
    with pytest.raises(ValueError, match="digest"):
        inspect(tmp_path, [item, item], gpas)
