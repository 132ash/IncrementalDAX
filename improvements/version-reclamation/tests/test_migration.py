"""A pair of compacted synthetic roots and stable, simultaneous reader samples."""
from hashlib import sha256
from importlib import import_module
import json
from struct import pack
from uuid import uuid4

import pytest

migration = import_module("improvements.version-reclamation.scripts.migration")


def fixture(folder, *, reuse=True):
    trace = folder / "source-trace"
    trace.mkdir()

    def write(name, data):
        (trace / name).write_bytes(data)
        return sha256(data).hexdigest()

    def source(inode, size):
        return dict(identity=[1, inode], generation=str(uuid4()), bytes=size)

    base = source(1, 1 << 20)
    old = source(2, 40 << 20)
    new = source(3, 6 << 12)

    def radix(name, sources, slot, generation, count, zero):
        uid = uuid4()
        node = pack("<8sQ16sQ", b"IDAXBLK1", 1, uid.bytes, 1).ljust(4096, b"\0")
        data = [(1 << 62) + (slot << 54) + n + 8 for n in range(count)] + [3 << 62] * zero
        data += [(1 << 62) + n + 8 for n in range(8)]
        write(str(uid) + ".nodes", node + pack(f"<{len(data)}Q", *data).ljust(4096, b"\0"))
        files = dict(files=[[101, 17, 4096 + 10, [[0, 2, 0]]]])
        digest = write(name + ".ext4", json.dumps(files).encode())
        return dict(version=1, entry=(2 << 62) + 1, level=1, image_bytes=512 * 512, generation=generation,
                    nodes=[dict(generation=str(uid), bytes=8192)], node_counts=[1], ext4_sha256=digest,
                    sources=sources, source_sectors=[8] + [0] * (slot - 1) + [count])

    parent = radix("p", [base, old], 1, 7, 32, 0)
    events, roots = [], {}
    for k, name in enumerate(("left", "right")):
        hit = bool(k and reuse)
        destination = new if not k or reuse else source(4, 6 << 12)
        roots[name] = radix(name, [base, None, destination], 2, 9, 16, 16)
        events.append(dict(kind="FORK", branch_id=name, parent_branch_id="p"))
        io = dict(discard_trace=True, trace_errors=0, discard_errors=0, discards=1,
                  discard_bytes=8 * 512, writes=0, write_bytes=0, fuas=0, flushes=0, trace_rows=1)
        stats = dict(pre_sources=[dict(base, slot=0, sectors=8), dict(old, slot=1, sectors=24)],
                     plan=dict(reason="low-liveness", selected=[1]), nodes_before=1,
                     sources_before=2, sources_after=2, live_bytes=12288, zero_bytes=4096,
                     read_bytes=4096 if hit else 12288, copied_bytes=0 if hit else 8192,
                     reuse=dict(state="hit" if hit else "miss", wait_ns=23, record_bytes=0,
                                reused_bytes=8192 if hit else 0))
        cap = dict(generation=9, sealed_generation=8, compaction=stats, native_io=io,
                   previous_upper=dict(data=dict(identity=[1, 100 + k])))
        text = migration.HEADER + "\n" + "".join(
            f"{b},1,{b+8},2,{b+8},8,{int(hit)}\n" for b in (0, 8)) + "16,1,24,-1,0,8,0\n"
        events.append(dict(kind="SNAPSHOT", branch_id=name, snapshot_id=name,
                           mutation_trace=dict(discard=write(name + ".discard", b"D,24,8\n"),
                                               migration=write(name + ".migration", text.encode())),
                           dax=dict(capture=cap)))
    pages = ([[1, 3, 4096, 7, 7], [1, 3, 8192, 8, None]] if reuse else
             [[1, 3, 4096, 7, None], [1, 4, 4096, None, 9]])
    sample = dict(readers=list(roots), roots=list(roots), pages=pages)
    events[1]["reader_samples"] = {"left.readers": write("left.readers", json.dumps(sample).encode())}
    return dict(events=events), [dict(saved={"p": parent}), dict(saved=roots)]


@pytest.mark.parametrize("reuse", [True, False])
def test_simultaneous_readers_and_migrated_intersection(tmp_path, reuse):
    run, records = fixture(tmp_path, reuse=reuse)
    result = migration.analyze(tmp_path, run, records)
    left, right = result["migrations"]
    assert left["old_pages"] == 3 and left["fresh_sectors"] == 0 and left["zero_bytes"] == 4096
    assert right["reused_bytes"] == (8192 if reuse else 0)
    pair, = result["relocation_pairs"]
    assert pair["common_pages"] == 3 and pair["shared_output_pages"] == (2 if reuse else 0)
    sample, = result["relocation_pfn"]
    assert sample["full_file_pages"] == 1 and sample["tail_pages"] == 1
    assert sample["same_pfn"] == int(reuse) and sample["different_pfn"] == int(not reuse)


@pytest.mark.parametrize("error", ["digest", "generation", "old", "new", "lost", "reuse", "reader"])
def test_stale_missing_and_mismatched_records_are_rejected(tmp_path, error):
    run, records = fixture(tmp_path)
    event = run["events"][-1]
    file = tmp_path / "source-trace/right.migration"
    if error == "generation":
        event["dax"]["capture"]["compaction"]["pre_sources"][1]["generation"] = str(uuid4())
    elif error == "reader":
        (tmp_path / "source-trace/left.readers").write_text("{}")
    else:
        data = file.read_bytes()
        if error == "old":
            data = data.replace(b"0,1,8,2", b"0,1,16,2")
        elif error == "new":
            data = data.replace(b"0,1,8,2,8", b"0,1,8,2,16")
        elif error == "reuse":
            data = data.replace(b",8,1\n", b",8,0\n")
        else:
            data = data.split(b"16,1,24")[0]
        file.write_bytes(data)
        if error != "digest":
            event["mutation_trace"]["migration"] = sha256(data).hexdigest()
    with pytest.raises(ValueError):
        migration.analyze(tmp_path, run, records)


def test_only_one_reader_migrated(tmp_path):
    run, records = fixture(tmp_path, reuse=False)
    right = run["events"][-1]
    right["dax"]["capture"]["compaction"] = None
    right["mutation_trace"].pop("migration")
    root = dict(records[0]["saved"]["p"], generation=8)
    records[1]["saved"]["right"] = root
    path = tmp_path / "source-trace/left.readers"
    data = json.loads(path.read_bytes())
    data["pages"][-1][1] = 2
    path.write_text(json.dumps(data))
    run["events"][1]["reader_samples"][path.name] = sha256(path.read_bytes()).hexdigest()
    result = migration.analyze(tmp_path, run, records)
    assert not result["relocation_pairs"]
    sample, = result["relocation_pfn"]
    assert sample["one_retained"] == sample["eligible"] == 2
    assert sample["different_pfn"] == 1


def test_discard_before_reallocation_must_not_be_replayed(tmp_path):
    run, records = fixture(tmp_path)
    event = run["events"][-1]
    # This overwrite of a moved page invalidates the parent's provenance.
    data = b"D,24,8\nD,0,8\nW,0,8\n"
    (tmp_path / "source-trace/right.discard").write_bytes(data)
    event["mutation_trace"]["discard"] = sha256(data).hexdigest()
    event["dax"]["capture"]["native_io"].update(discards=2, discard_bytes=8192,
                                                writes=1, write_bytes=4096, trace_rows=3)
    with pytest.raises(ValueError, match="fresh writes"):
        migration.analyze(tmp_path, run, records)


def test_partial_sector_not_counted_as_whole_shared_page(tmp_path):
    run, records = fixture(tmp_path, reuse=False)
    trace = tmp_path / "source-trace"
    event = run["events"][-1]
    root = records[1]["saved"]["right"]
    node = trace / (root["nodes"][0]["generation"] + ".nodes")
    data = node.read_bytes()
    node.write_bytes(data[:4096] + pack("<Q", 3 << 62) + data[4104:])
    root["source_sectors"][2] -= 1
    cap = event["dax"]["capture"]
    cap["compaction"]["pre_sources"][1]["sectors"] -= 1
    cap["compaction"]["live_bytes"] -= 512
    cap["native_io"].update(discards=2, discard_bytes=9 * 512, trace_rows=2)
    data = (trace / "right.migration").read_bytes().replace(b"0,1,8,2,8,8,0", b"1,1,9,2,9,7,0")
    for name, raw in (("discard", b"D,24,8\nD,0,1\n"), ("migration", data)):
        (trace / ("right." + name)).write_bytes(raw)
        event["mutation_trace"][name] = sha256(raw).hexdigest()
    result = migration.analyze(tmp_path, run, records)
    assert result["migrations"][1]["partial_pages"] == 1
    assert result["relocation_pairs"][0]["common_sectors"] == 23
    assert result["relocation_pfn"][0]["eligible"] == 1


def test_later_readers_still_need_the_same_file_version(tmp_path):
    run, records = fixture(tmp_path)
    trace = tmp_path / "source-trace"
    children = {}
    for name, parent in (("a", "left"), ("b", "right")):
        old = records[-1]["saved"][parent]
        files = json.loads((trace / (parent + ".ext4")).read_bytes())
        if name == "b":
            files["files"][0][1] += 1
        data = json.dumps(files).encode()
        (trace / (name + ".ext4")).write_bytes(data)
        children[name] = dict(old, generation=10, ext4_sha256=sha256(data).hexdigest())
        run["events"].append(dict(kind="FORK", branch_id=name, parent_branch_id=parent))
        run["events"].append(dict(kind="SNAPSHOT", branch_id=name, dax=dict(capture=dict(compaction=None))))
    records.append(dict(saved=children))
    data = json.dumps(dict(readers=["a", "b"], roots=["a", "b"], pages=[[1, 3, 4096, 7, 7]])).encode()
    (trace / "a.readers").write_bytes(data)
    run["events"][-3]["reader_samples"] = {"a.readers": sha256(data).hexdigest()}
    row, = migration.analyze(tmp_path, run, records)["relocation_history"]
    assert row["cohort"] == "overlap" and row["eligible"] == 2 and row["same_pfn"] == 1
    assert row["full_file_pages"] == row["file_same_pfn"] == 0
    # The same inode number after a new generation no longer justifies file sharing.
    view = migration.View(children["a"], trace)
    original = ((1, 2, "parent"), 1)
    old = {original: migration.Move(0, ((1, 3, "obsolete"), 1), 0, 255)}
    assert not migration.advance(view, old, {})
