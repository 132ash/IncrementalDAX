"""Offline decoder for IDAXBLK1. Count sector offsets, excluding immutable base."""
import struct
from uuid import UUID

from .events import check

FANOUT = 512
PAGE = struct.Struct("<512Q")
VALUE = (1 << 54) - 1


def offsets(root, directory, *, visitors=None, zero=None):
    """Return incremental masks. Explicit visitors may also inspect base slot zero."""
    check(root["version"] == 1 and root.get("protected_prefix", True)
          and 1 <= root["level"] <= 6 and root["image_bytes"] % 512 == 0, "invalid root")
    bodies = root["sources"]
    counts = [0] * len(bodies)
    node_counts = [0] * len(root["nodes"])
    marked = {slot: bytearray(body["bytes"] // 512) for slot, body in enumerate(bodies)
              if slot and body}
    files = {}
    for slot, item in enumerate(root["nodes"]):
        if not item:
            continue
        generation = UUID(item["generation"])
        data = (directory / f"{generation}.nodes").read_bytes()
        magic, version, uuid, pages = struct.unpack_from("<8sQ16sQ", data)
        check((magic, version, uuid) == (b"IDAXBLK1", 1, generation.bytes)
              and (pages + 1) * PAGE.size == len(data) == item["bytes"], "index header mismatch")
        files[slot] = data

    sectors = root["image_bytes"] // 512

    def visit(entry, level, start):
        if entry == 0:
            return
        kind, slot, offset = entry >> 62, (entry >> 54) & 255, entry & VALUE
        span = FANOUT ** level
        check(start < sectors, "entry past end of image")
        if kind == 2:
            check(level and offset and slot in files and offset * PAGE.size < len(files[slot]),
                  "invalid index node")
            node_counts[slot] += 1
            children = PAGE.unpack_from(files[slot], offset * PAGE.size)
            step = span // FANOUT
            for i, child in enumerate(children):
                if child:
                    visit(child, level - 1, start + i * step)
            return
        check(kind in (1, 3) and start + span <= sectors, "invalid leaf")
        if kind == 3:  # Explicit ZERO, no source retained.
            if zero is not None:
                zero(start, span)
            return
        check(slot < len(bodies) and bodies[slot] and
              (offset + span) * 512 <= bodies[slot]["bytes"], "invalid body reference")
        counts[slot] += span
        if visitors and slot in visitors:
            visitors[slot](start, offset, span)
        if slot:
            if span == 1:
                marked[slot][offset] = 1
            else:
                marked[slot][offset:offset + span] = b"\x01" * span

    visit(root["entry"], root["level"], 0)
    check(counts == root["source_sectors"] and node_counts == root["node_counts"],
          "sector or node counts differ from sealed root")
    result = {}
    for slot, hits in marked.items():
        body = bodies[slot]
        # One bit set per byte lets int.bit_count() count unique sectors directly.
        key = (*body["identity"], body["generation"])
        result[key] = result.get(key, 0) | int.from_bytes(hits, "little")
    return result


def union(roots):
    """The second result counts each offset shared by two or more roots once."""
    live, shared = {}, {}
    for ranges in roots:
        for key, mask in ranges.items():
            previous = live.get(key, 0)
            shared[key] = shared.get(key, 0) | (previous & mask)
            live[key] = previous | mask
    return live, sum(bits.bit_count() for bits in shared.values()) * 512
