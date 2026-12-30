"""The public proof must keep unknowns, negative gains and cleared failures."""
from concurrent.futures import Future
from hashlib import sha256
from struct import pack
from types import SimpleNamespace
import pytest

from evaluation.checkpoint.probes.stream import PAGE, PRESENT, RECORD
from evaluation.checkpoint.rollout.cache import Cache
from evaluation.checkpoint.rollout.diagnose import LatestReaderProbe, PROGRESS_CHANGED, ReaderProbe, sweep
from evaluation.checkpoint.rollout.pages import aligned, compare, observe, readers
from evaluation.checkpoint.rollout.readers import Cut, Reader, apply_clear, clear_window, frozen
from evaluation.checkpoint.rollout.versions import Published


def test_only_the_latest_pending_observation_survives_a_busy_boundary():
    running = Future()
    assert running.set_running_or_notify_cancel()
    submitted = []

    def submit(fn, engine, group, event, stop):
        assert fn is sweep
        submitted.append((group, event))
        return Future()

    for probe in (ReaderProbe, LatestReaderProbe):
        sampler = SimpleNamespace(pool=SimpleNamespace(submit=submit), jobs={"a": running},
                                  latest=probe.latest, superseded=0, stop=object())
        probe.submit(sampler, None, "first", "b")
        if not probe.latest:
            assert list(sampler.jobs) == ["a"] and not submitted
            continue
        pending = sampler.jobs["b"]
        probe.submit(sampler, None, "last", "c")
        assert running.running() and pending.cancelled() and sampler.superseded == 1
        assert list(sampler.jobs) == ["a", "c"] and submitted == [("first", "b"), ("last", "c")]
    assert sweep(None, {}, "c", SimpleNamespace(is_set=lambda: True)) is None


KEY = (1, 7, 0)
SRC = (5, 11, 0)
VER = ("root", "name", "content", 0)
TREE = {"root": None, "parent": "root", "a": "parent", "b": "parent", "c": "root"}
BINDING = dict(binding=1, generation=7, offset=0, length=PAGE, slot=1, kind=0, identity=[5, 11])


def test_directory_digests_use_the_existing_ext4_walk():
    blocks = []

    def inode(number):
        row = bytearray(100)
        row[1], row[26], row[34], row[40] = 0x40, 1, 8, number
        return row

    def block(number):
        blocks.append(number)
        name, kind = {2: (b"out", 2), 3: (b"sample", 1)}[number]
        return (pack("<IHBB", number+1, PAGE, len(name), kind) + name).ljust(PAGE, b"\0")

    disk = SimpleNamespace(inode_record=inode, block=block, extents=lambda raw, depth: [(0, 1, raw[0])])
    parents = {}
    file, directory, root = (sha256(path).hexdigest() for path in (b"/out/sample", b"/out", b""))
    assert Published.names(disk, {4}) == Published.names(disk, {4}, parents) == {4: file}
    assert blocks == [2, 3, 2, 3]
    assert parents == {file: directory, directory: root, root: None}


def event(tag, extra=0, size=1, pos=0):
    return RECORD.pack(pos, size, *KEY[:2], extra, ord(tag))


def cut(marker=b""):
    cache = Cache()
    cache.event(KEY, "+", 1)
    live = {KEY: (SRC, VER)}
    return Cut(live, cache, apply_clear(live, cache, marker), len(marker) // RECORD.size,
               sha256((marker or event("Z"))[-RECORD.size:]).hexdigest(), [BINDING])


def reader(events, source, kind="TOOL", indexed=False, begin=0):
    count = source.cursor
    end = count + len(events) // RECORD.size
    meta = dict(start=count, end=end, ops=[dict(start=count + begin, end=end, kind=kind)],
                inherited_marker=source.marker)
    return Reader(source, meta, events, indexed)


def shot(end, start=None):
    return dict(progress=1, start=start if start is not None else end, end=end)


def ram(a=41, b=41):
    return [pack("<QQ", 0, PRESENT | pfn) for pfn in (a, b)]


def test_clear_requires_matched_task_deletion_inherited_before_refill():
    marker = event("[", 23) + event("d", 1) + event("]", 23)
    parent = cut(marker)
    assert KEY in parent.cache.lost and parent.status[KEY] == "cleared"
    meta = {"cut": 11, "start": 10}
    assert clear_window(meta, event("Z") + marker + event("-"), True) == marker
    for tail in (event("d"), marker * 2, event("[", 8) + event("]", 10), marker[:-32]):
        with pytest.raises(ValueError):
            clear_window(meta, event("Z") + tail, True)
    with pytest.raises(ValueError):
        Reader(parent, {"start": 0, "ops": []}, b"", False)
    events = event("+", 1) + event("R")
    assert reader(events, parent).sample(shot(5), ram(), {}) == {VER: (41, "refill", "cleared")}
    assert reader(events, parent, begin=1).sample(shot(5), ram(), {})[VER][2] == "unconfirmed_refill"
    assert reader(event("+", 1), parent).sample(shot(4), ram(), {}) == {}
    assert cut(event("-", 1) + event("[", 1) + event("]", 1)).status[KEY] == "absent"
    assert cut(event("[", 1) + event("d", 2) + event("]", 1)).status[KEY] == "unknown"
    assert cut(event("[", 1) + event("]", 1)).status[KEY] == "skipped"


def test_mutation_and_ordinary_eviction_cancel_a_sample():
    for kind in ("T", "V", "X", "N", "L", "P", "H", "w", "W", "-", "U", "A"):
        r = reader(event("R") + event(kind, 10 if kind == "A" else 1), cut())
        r.ops[0]["end"] = 1
        assert r.sample(shot(2, 1), ram(), {}) == {}
    assert reader(event("R"), cut()).sample(shot(1), ram(7, 8), {})[VER][0] is None
    assert reader(event("R"), cut()).sample(shot(1), ram(), {})[VER][1] == "inherited"


def test_only_successful_incremental_copies_are_confirmed():
    for tag in (1, 2, 3):
        r = reader(event("D", tag, PAGE), cut(), indexed=True)
        result = r.sample(shot(1), ram(), {SRC: 42})
        assert bool(result.get(VER, (None,))[0]) == (tag == 1)
        assert len(r.tool) == (tag in (1, 2))
    for kind in ("SCORE", "VERIFY", "ARTIFACT"):
        r = reader(event("R"), cut(), kind)
        assert r.sample(shot(1), ram(), {}) == {}
        assert r.counts()["demand"][kind] == 1
    with pytest.raises(ValueError):
        reader(event("D", 1, PAGE), cut()).advance(1)
    with pytest.raises(ValueError):
        reader(event("D", 1, PAGE, PAGE), cut(), indexed=True).advance(1)


def group(a, b, route="mapped", status=None):
    return {"a": (a, route, status), "b": (b, route, status)}


def test_different_readers_versions_and_unstable_frames_stay_unknown():
    old = {VER: group(1, 2)}
    for other in ({VER: group(9, None)}, {VER: group(9, 9) | {"c": (9, "mapped", None)}},
                  {("root", "file", "content", 0): group(9, 9)}, {}):
        row = compare({"S": old, "I": other}, "S", TREE)["graph"]
        assert row["unknown"] > 0 and row["G_mib"] is None
    assert readers({"a": {VER: (7, "inherited", None)}}) == {}
    with pytest.raises(ValueError):
        readers({"a": {VER: (7, "inherited", None), ("parent", 0): (7, "mapped", None)}})


def test_zero_baseline_negative_gain_and_failed_clear_remapping_stay_in_denominator():
    a, b = VER, (*VER[:3], 1)
    samples = {"S": {a: group(1, 1), b: group(2, 2)},
               "D": {a: group(1, 2, "refill", "cleared"), b: group(3, 4, "refill", "cleared")},
               "I": {a: group(5, 5), b: group(6, 7, "refill")}}
    row = compare(samples, "S", TREE)["graph"]
    assert row["G_mib"] == -1/256 and row["eliminated"] is None
    row = compare(samples, "D", TREE)["cuts"]["parent"]
    assert row["G_mib"] == 1/256 and row["eliminated"] == 0.5
    assert row["after_clear"]["paired"] == 2 and row["after_clear_mapped"]["paired"] == 1
    assert row["after_clear_all_readers"]["paired"] == 2


def test_rebuilt_readers_are_selected_from_d_only_after_full_pairing():
    tree = dict(TREE, c="parent")
    samples = {"S": {VER: group(1, 1) | {"c": (2, "refill", None)}},
               "D": {VER: group(3, 4, "refill", "cleared") | {"c": (5, "refill", "unconfirmed_refill")}},
               "I": {VER: group(6, 6) | {"b": (7, "refill", None), "c": (6, "mapped", None)}}}
    for base, gain in (("S", -1/256), ("D", 0)):
        row = compare(samples, base, tree)["graph"]
        assert row["pages_by_readers"] == {3: 1}
        assert row["after_clear"]["pages_by_readers"] == {2: 1}
        assert row["after_clear"]["G_mib"] == gain
        assert row["after_clear_mapped"]["paired"] == row["after_clear_all_readers"]["paired"] == 0
    # Even a reader outside the qualifying pair cannot be silently dropped.
    del samples["S"][VER]["c"]
    subset = compare(samples, "D", tree)["graph"]["after_clear"]
    assert subset["paired"] == 0 and subset["unknown"] == 1 and subset["coverage"] == 0


def test_multiple_clears_never_pool_single_readers_or_duplicate_one_version():
    tree = dict(TREE, second="root", c="second", d="second")
    rebuilt = group(1, 2, "refill", "cleared") | {"c": (3, "refill", "cleared"), "d": (4, "refill", "cleared")}
    indexed = {n: (5, "mapped", None) for n in rebuilt}
    samples = {"D": {VER: rebuilt}, "I": {VER: indexed}}
    result = compare(samples, "D", tree)
    for owner in ("parent", "second"):
        assert result["cuts"][owner]["after_clear"]["pages_by_readers"] == {2: 1}
    assert result["cuts"]["root"]["after_clear"]["paired"] == 0
    assert result["graph"]["after_clear"]["pages_by_readers"] == {4: 1}
    assert result["graph"]["after_clear"]["G_mib"] == 3/256
    assert result["graph"]["after_clear_all_readers"]["paired"] == 0
    rebuilt["b"], rebuilt["d"] = (2, "refill", "absent"), (4, "refill", "lost_in_child")
    row = compare(samples, "D", tree)["graph"]
    assert row["paired"] == 1 and row["after_clear"]["candidates"] == 0


def test_clear_coverage_includes_missing_frames_and_tracks_unaligned_progress():
    t = (("a", 1), ("b", 2))
    other = (("a", 2), ("b", 2))
    second = (*VER[:3], 1)
    rebuilt = {k: group(1, 2, "refill", "cleared") for k in (VER, second)}
    for missing in (group(None, 4), group(3, 3) | {"c": (3, "mapped", None)}):
        right = {VER: group(3, 3), second: missing}
        answer = aligned({"D": {t: rebuilt, other: rebuilt}, "I": {t: right}}, "D", TREE)
        row = answer["points"][0]["cuts"]["parent"]["after_clear"]
        assert row["paired"] == row["unknown"] == 1 and row["coverage"] == .5
        assert answer["unaligned_page_observations"] == {"D": 2, "I": 0}


def test_feedback_clock_rejects_delayed_or_moving_progress_with_unchanged_cursor():
    for feedback in (9, 15, 20):
        r = reader(event("R"), cut())
        r.ops[0].update(feedback_ns=5)
        r.ops.append(dict(kind="TOOL", start=1, end=1, feedback_ns=feedback))
        with pytest.raises(ValueError, match="progress changed"):
            r.sample(dict(shot(1), window_ns=[10, 20]), ram(), {})
        # A delayed job or a completion during the sweep must not write a sample.
        capture = dict(sources=[], guest_root=dict(incremental_dax=False))
        engine = SimpleNamespace(now=iter([10, 20]).__next__, saves={"parent": {"dax": {"capture": capture}}})
        cap = SimpleNamespace(meta=dict(ops=r.ops), head=lambda: 1, ring=SimpleNamespace(spans=[]))
        group = {"child": (cap, SimpleNamespace(parent="parent"), 1)}
        assert sweep(engine, group, "e", SimpleNamespace(is_set=lambda: False)) == PROGRESS_CHANGED
    r.ops[-1]["feedback_ns"] = 21
    assert r.sample(dict(shot(1), window_ns=[10, 20]), ram(), {})[VER][0] == 41


def test_codex_requires_new_feedback_protocol_and_reports_discarded_windows():
    graph = dict(origin="codex-cli", waves=[])
    events = [dict(kind="TOOL", branch_id="a", event_id="e")]
    evidence = dict(layouts={}, metadata={}, shots={"e": PROGRESS_CHANGED})
    with pytest.raises(ValueError, match="feedback timing"):
        observe(None, graph, events, evidence, "", "D")
    points, stats = observe(None, graph, events, dict(evidence, progress_version=2), "", "D")
    assert not points and stats["triggers"] == stats["progress_changed"] == 1 and stats["completed"] == 0


def test_peak_takes_one_aligned_progress_vector_not_each_cuts_peak():
    at = (("a", 2), ("b", 2), ("c", 1))
    later = (*at[:2], ("c", 3))
    first, second = {VER: group(1, 2)}, {VER: group(4, 4)}
    all_three = {VER: group(1, 2) | {"c": (3, "refill", None)}}
    shared = {VER: group(4, 4) | {"c": (4, "mapped", None)}}
    result = aligned({"S": {at: first, later: all_three, (("a", 1),): first},
                      "I": {at: second, later: shared}}, "S", TREE)
    assert (result["aligned"], result["unaligned"], result["peak_G_mib"]) == (2, 1, 2/256)
    assert result["points"][result["peak_index"]]["graph"]["paired"] == 1
    assert result["points"][result["peak_index"]]["cuts"].keys() == {"root"}


def test_successful_owner_write_must_survive_in_a_named_sealed_extent():
    events = event("+", 1) + event("w", 1, PAGE) + event("W", 0, PAGE) + event("Z")
    meta = dict(start=0, cut=4, end=4, ops=[dict(kind="TOOL", start=0, end=3)])
    root = Reader(None, meta, events, False)
    root.advance(4)
    layout = dict(files=[[1, 7, PAGE, [[0, 1, *SRC]]]], versions=[[1, 7, "name", "content"]])
    snap, counts = frozen("root", meta, events, layout, dict(bindings=[BINDING]), root, False)
    assert counts["new_files"] == counts["new"] == 1 and snap.live == {KEY: (SRC, VER)}
    layout["versions"] = []
    snap, counts = frozen("root", meta, events, layout, dict(bindings=[BINDING]), root, False)
    assert not snap.live and counts["unidentified"] == 1


def test_incomplete_third_reader_is_not_dropped_to_manufacture_a_pair():
    sample = reader(event("R"), cut()).sample(dict(progress=0, start=1, end=1), ram(), {})
    first = readers({"a": {VER: (1, "refill", None)}, "b": {VER: (2, "refill", None)}, "c": sample})
    other = {VER: group(8, 8)}
    row = compare({"S": first, "I": other}, "S", TREE)["graph"]
    assert row["unknown"] == 1 and row["paired"] == 0


def test_carry_requires_unchanged_path_and_sealed_source():
    meta = dict(start=0, end=1, cut=1, ops=[])
    source = cut()
    meta["inherited_marker"] = source.marker
    events = event("Z")
    r = Reader(source, meta, events, False)
    r.advance(1)
    for path, addr, keep in (("name", SRC, True), ("other", SRC, False), ("name", (5, 11, PAGE), False)):
        layout = dict(files=[], versions=[], carried=[[1, 7, path, [[0, 1, *addr]]]])
        state, _ = frozen("parent", meta, events, layout, dict(bindings=[BINDING]), r, False)
        assert bool(state.live) == keep


def test_csv_marks_only_the_combined_graph_maximum_and_keeps_unknowns():
    from evaluation.checkpoint.rollout.pages import table
    one = (("a", 2), ("b", 2))
    records = {"S": {one: {VER: group(1, 2)}}, "I": {one: {VER: group(7, 7)}}}
    pair = aligned(records, "S", TREE)
    missing = aligned(dict(records, D={}), "S", TREE)
    rows = list(table(dict(graph="id", comparisons={"S": pair}, intersection={"S": missing})))
    assert [(r["cut"], r["graph_peak"]) for r in rows[:-1]] == [("graph", 1), ("parent", 0)]
    assert rows[-1]["aligned"] == 0 and "G_mib" not in rows[-1]


def test_owner_clear_cursor_quiet_interval_and_later_fork():
    prefix = event("+", 1) + event("w", 1, PAGE) + event("W", 0, PAGE)
    events = prefix + event("Z") + event("[", 8) + event("d", 1) + event("]", 8)
    meta = dict(start=0, cut=4, end=7, ops=[dict(kind="TOOL", start=0, end=3), dict(kind="TOOL", start=3, end=3)])
    root = Reader(None, meta, events, False)
    root.advance(4)
    layout = dict(files=[[1, 7, PAGE, [[0, 1, *SRC]]]], versions=[[1, 7, "name", "content"]])
    state, counts = frozen("root", meta, events, layout, dict(bindings=[BINDING]), root, True)
    assert state.cursor == 7 and counts["quiet_cleared"] == counts["clear"]["cleared"] == 1
    assert reader(event("+", 1) + event("R"), state).sample(shot(9), ram(), {})[VER][2] == "quiet_cleared"
    with pytest.raises(ValueError):
        Reader(state, dict(start=state.cursor, inherited_marker="bad"), events, False)
    observations = {"D": {VER: group(1, 2, "refill", "quiet_cleared")}, "I": {VER: group(3, 3)}}
    assert compare(observations, "D", TREE)["graph"]["after_clear_quiet"]["paired"] == 1
