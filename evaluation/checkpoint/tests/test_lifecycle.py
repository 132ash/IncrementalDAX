"""Read-only bitmap, event ring and host observation checks."""
import io
import os
import struct
from types import SimpleNamespace

import pytest

from evaluation.checkpoint.lifecycle import allocation, changed_inodes, mapping_line, shared_observation
from evaluation.checkpoint.probes import stream


def test_mapping_preserves_device_offset_and_deleted_filename():
    line = "1000-3000 r--p 0000c000 fd:0a 42 /tmp/test layer (deleted)"
    assert mapping_line(line) == dict(start=4096, end=12288, permissions="r--p", offset=49152,
                                      device=os.makedev(253, 10), inode=42,
                                      mapping_path="/tmp/test layer (deleted)")
    assert mapping_line("1000-3000 rw-p 00000000 00:00 0")["mapping_path"] == ""
    assert mapping_line("Size: 8 kB") is None


def test_bitmap_skips_uninitialized_groups_and_checks_free_counts():
    data = [bytearray(4096) for _ in range(3)]
    sb = data[0]
    for k, value in ((4, 16), (28, 2), (32, 8)):
        struct.pack_into("<I", sb, 1024 + k, value)
    struct.pack_into("<I", data[1], 0, 2)
    struct.pack_into("<H", data[1], 12, 5)
    struct.pack_into("<H", data[1], 32 + 18, 2)
    data[2][0] = 7
    root = SimpleNamespace(block=data.__getitem__, dsize=32)
    assert allocation(root)["groups"] == ["07", None]
    data[2][0] = 15
    with pytest.raises(ValueError, match="free count"):
        allocation(root)
    struct.pack_into("<I", sb, 1024 + 100, 512)
    with pytest.raises(ValueError, match="bigalloc"):
        allocation(root)


def test_changed_inodes_only_read_allocated_records_in_incremental_pages():
    data = [bytearray(4096) for _ in range(5)]
    struct.pack_into("<I", data[0], 1024, 32)
    struct.pack_into("<I", data[0], 1024 + 84, 2)
    struct.pack_into("<II", data[1], 4, 2, 3)
    data[2][0] = 3
    data[2][2] = 3
    struct.pack_into("<I", data[3], 256 + 100, 42)
    root = SimpleNamespace(block=data.__getitem__, dsize=32, ipg=32, isize=256,
                           sector=lambda s: (int(s == 25), 0),
                           inode=lambda ino, gen: (4096, [[0, 1, 6]]))
    assert list(changed_inodes(root, 8)) == [[2, 42, 4096, [[0, 1, 6]]]]


def test_ring_wrap_and_overflow_follow_installed_capacity(tmp_path):
    # Use two pages to force wrap without allocating a diagnostic ring.
    count = 2 * stream.PAGE // stream.RECORD.size
    path = tmp_path / "mem"
    path.write_bytes(bytes(stream.PAGE) + b"x" * stream.PAGE + b"y" * stream.PAGE)
    with path.open("rb") as mem:
        ring = stream.Stream.__new__(stream.Stream)
        ring.rows, ring.cursor = count, count - 1
        ring.mem, ring.file = mem, io.BytesIO()
        ring.addr = [0, stream.PAGE, 2 * stream.PAGE]
        ring.head = lambda: count + 1
        assert ring.drain() == b"y" * stream.RECORD.size + b"x" * stream.RECORD.size
        ring.head = lambda: 2 * count + 2
        with pytest.raises(ValueError, match="overflow"):
            ring.drain()


def test_unstable_or_missing_source_pfn_is_not_shared(monkeypatch):
    key = (1, 42, 4096)
    observations = iter([10, 10, 11, 10, 10, 10])
    monkeypatch.setattr("evaluation.checkpoint.lifecycle.resident",
                        lambda p, sources: {key: next(observations)})
    assert shared_observation(["left", "right"], {"sources": []}) == [[*key, None, 10]]
