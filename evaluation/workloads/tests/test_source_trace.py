"""Sealed bundles with overlapping and disappearing physical sector references."""
import json
import struct
from types import SimpleNamespace
from uuid import uuid4

import pytest
from evaluation.workloads.runner.source_ranges import offsets, union
from evaluation.workloads.runner.source_trace import SourceTrace


def test_trace_and_ranges(tmp_path):
    trace = SourceTrace(tmp_path / "trace")
    body, node, zero = 1 << 62, 2 << 62, 3 << 62
    saved = tmp_path / "root"
    saved.mkdir()
    resources = {}

    def publish(data):
        path = saved / "new"
        path.write_bytes(data)
        path.chmod(0o444)
        identity = [path.stat().st_dev, path.stat().st_ino]
        path = path.rename(saved / "source-{}-{}".format(*identity))
        resources[path] = identity
        return dict(path=str(path), bytes=len(data), generation=str(uuid4()))

    base = publish(b"b" * 8192)
    increment = publish(b"i" * 8192)
    root = dict(version=1, level=1, image_bytes=4096, entry=node + 1, generation=1,
                sources=[base, increment], node_counts=[1], source_sectors=[1, 3])
    for label, first in (("left", 2), ("right", 3)):
        generation = uuid4()
        header = struct.pack("<8sQ16sQ", b"IDAXBLK1", 1, generation.bytes, 1)
        entries = [body, zero, 0, *(body + (1 << 54) + first + i for i in range(3))]
        data = header.ljust(4096, b"\0") + struct.pack("<6Q", *entries).ljust(4096, b"\0")
        metadata = publish(data)
        metadata["generation"] = str(generation)
        root["nodes"] = [metadata]
        (saved / "root.json").write_text(json.dumps(root))
        bindings = [dict(kind=0, slot=i, identity=resources[p]) for i, p in enumerate(list(resources)[:2])]
        bindings.append(dict(kind=1, slot=0, identity=list(resources.values())[-1]))
        capture = dict(bindings=bindings)
        engine = SimpleNamespace(saves={label: {"dax": {"capture": capture}}}, graph={"digest": "d"},
                                 now=lambda: 1, bundle=lambda name: saved, handles={label: True})
        trace.before(engine, [label])
        trace.after(engine)
    assert all(p.stat().st_nlink == 1 for p in resources)
    rows = [json.loads(line) for line in (trace.out / "waves.jsonl").read_bytes().splitlines()]
    assert len(list(trace.out.glob("*.nodes"))) == 2
    for path in resources:
        path.unlink()
    assert trace.linked() == []
    roots = [next(iter(row["saved"].values())) for row in rows]
    masks = [offsets(r, trace.out) for r in roots]
    live, shared = union(masks)
    assert len(live) == 1 and next(iter(live.values())).bit_count() == 4
    assert shared == 1024 and union([*masks, masks[0]])[1] == 1536
    assert (next(iter(live.values())) & ~next(iter(masks[1].values()))).bit_count() == 1
    roots[0]["source_sectors"][1] = 2
    with pytest.raises(ValueError, match="sector or node"):
        offsets(roots[0], trace.out)
    roots[0]["entry"] = node + 2
    with pytest.raises(ValueError, match="invalid index node"):
        offsets(roots[0], trace.out)
