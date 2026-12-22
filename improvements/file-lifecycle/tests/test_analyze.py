"""Exercise real release boundaries without launching VMs or a model."""
import importlib
import json

import pytest

analysis = importlib.import_module("improvements.file-lifecycle.scripts.analyze")


def test_page_alignment():
    # Eight consecutive dead sectors straddle a page boundary. Only page 2 is full.
    marks = int.from_bytes(b"\0" + b"\1" * 8 + b"\0" * 7 + b"\1" * 8, "little")
    assert analysis.page_bytes(marks, full=True) == 4096
    assert analysis.page_bytes(marks, full=False) == 3 * 4096


def test_block_order_groups():
    # Offset order differs from LBA order. Both halves have some dead sectors.
    builder = analysis.LbaGroups(4096 * 4, 32)
    for i, page in enumerate([1, 3, 2, 0]):
        builder(i * 8, page * 8, 8)
    parts = builder.masks(int.from_bytes(b"\1" * 32, "little"))
    remaining = {"body": int.from_bytes(b"\1" * 16, "little")}
    assert analysis.group_cost({"body": parts}, remaining, 2) == (0, 8192)
    assert analysis.group_cost({"body": parts}, remaining, 4) == (8192, 0)


def test_release_and_inode_reuse(tmp_path, monkeypatch):
    # The last fork retains a proper subset of the parent's sectors. Its
    # sibling is never saved. A later body reuses the inode, with a new UUID.
    old, new = (1, 42, "old"), (1, 42, "new")
    offsets = {"a": {old: 0x010101}, "b": {old: 0x0101}, "c": {new: 1}}

    def read(root, _, visitors):
        for visitor in visitors.values():
            visitor(0, 0, visitor.sectors)
        return offsets[root["generation"]]

    monkeypatch.setattr(analysis, "offsets", read)
    records, waves, events = [], [], []
    parent = None
    for label in ("a", "b", "c", None):
        release = [parent] if parent else []
        keys = offsets.get(label, {})
        saved = {}
        if label:
            key, = keys
            total = keys[key].bit_count()
            body = dict(identity=[1, 42], bytes=8192, generation=key[2])
            root = dict(generation=label, sources=[None, body], source_sectors=[0, total])
            saved[label] = root
            cap = dict(generation=label, sources=[dict(body, slot=1, live_bytes=512 * total)], compaction=None)
            events.append(dict(kind="SNAPSHOT", branch_id=label, dax={"capture": cap}))
        if parent:
            events.append(dict(kind="RELEASE", branch_id=parent))
        def entry(k):
            return dict(identity=list(k[:2]), generation=k[2], allocated=4096)
        records.append(dict(graph="d", saved=saved, before_ns=len(records)*2, after_ns=len(records)*2+1,
                            before=[entry(k) for k in offsets.get(parent, {}) | keys],
                            after=[entry(k) for k in keys], held=list(saved)))
        waves.append(dict(paths=[dict(id=label or "end", save=label)], release=release))
        parent = label
    path = tmp_path / "waves.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    rows, _ = analysis.summarize(dict(digest="d", waves=waves), dict(events=events), tmp_path)
    assert [r["stranded"] for r in rows] == [0, 512, 0, 0]
    assert [r["exited"] for r in rows] == [0, 0, 4096, 4096]
    assert rows[-1]["next_linked"] is None
    assert [r["next_barrier_ns"] for r in rows] == [1, 1, 1, None]
    waves[-1]["release"] = []
    with pytest.raises(ValueError, match="release order"):
        analysis.summarize(dict(digest="d", waves=waves), dict(events=events), tmp_path)
