"""The attribution identities can be checked without private traces or pagemaps."""
from collections import Counter, defaultdict
from hashlib import sha256
from importlib import import_module
from types import SimpleNamespace

import pytest

cache = import_module("evaluation.test1-e2e.maven.scripts.page_cache")
deep = import_module("evaluation.test1-e2e.maven.scripts.tvcache_pages")
DATA = cache.DATA.parent / "cache"


def test_created_version_is_counted_once_and_requires_directory_evidence():
    root, path, directory = (sha256(p).hexdigest() for p in (b"", b"/target/test", b"/target"))
    layouts = dict(n0=dict(path_parents={path: directory, directory: root, root: None}), n1=dict(path_parents={}))
    versions = [("n0", path, "content", i) for i in range(2)]
    cut = SimpleNamespace(live={i: (None, version) for i, version in enumerate(versions)}, status={0: "cleared"})
    labels = {}
    rows = list(deep.creation("D", layouts, dict(n0=cut, n1=cut), {versions[0]: {"a", "b"}},
                              {directory: "target"}, labels))
    assert labels == {path: "target"}
    assert rows == [dict(arm="D", cut="n0", family="target", new_files=1, new=2,
                         single_reader=0, multiple_readers=1, cleared_here=1)]
    for evidence in ({}, {path: path}, {path: None}):
        with pytest.raises(ValueError):
            deep.category(path, evidence, {})


def test_three_way_clear_uses_all_readers_and_keeps_fallback():
    at = (("a", 1), ("b", 2))
    versions = [("n0", label, "content", 0) for label in ("api", "core", "jdk")]
    runs = {arm: {at: {}} for arm in "SDI"}
    for i, version in enumerate(versions):
        runs["S"][at][version] = dict(a=(1, "inherited", None), b=(1, "inherited", None))
        runs["D"][at][version] = dict(a=(2, "refill", "cleared"), b=(3, "refill", "cleared"))
        runs["I"][at][version] = dict(a=(4, "mapped", None), b=[(4, "mapped", None),
                                                               (5, "refill", None), (None, "mapped", None)][i])
    runs["S"][(("a", 2), ("b", 2))] = {}
    rows = list(deep.point_rows(runs, dict(a="n0", b="n0", n0=None), {v[1]: v[1] for v in versions}))
    assert {r["point"] for r in rows} == {0}
    cleared, = [r for r in rows if r["family"] == "all" and r["subset"] == "after_clear"]
    assert (cleared["paired"], cleared["unknown"], cleared["G_D_mib"], cleared["G_S_mib"]) == (2, 1, 1/256, -1/256)
    strict = {r["family"]: r["paired"] for r in rows if r["subset"] == "after_clear_mapped"}
    assert strict == {"all": 1, "api": 1, "core": 0, "jdk": 0}


def test_cleared_siblings_and_cross_parent_reuse():
    parents = dict(a="p", b="p", c="q", d="q", e="z")
    version = ("trunk0", "file", "content", 42)
    groups = {
        "S": {name: (frame, "inherited", None) for name, frame in zip(parents, [1, 1, 2, 2, 2])},
        "D": {name: (frame, "refill", "quiet_cleared") for frame, name in enumerate(parents, 1)},
        "I": {name: (1, "mapped", None) for name in parents},
    }
    samples = {k: {version: group} for k, group in groups.items()}
    n, counts = cache.aggregate(samples, parents, ({("file", "content")}, set()))
    assert n == counts["origin/trunk0/repo"]["pages"] == 1
    assert counts["all"]["D"] == 4
    # Two families, one shared version. The fifth reader has no cleared sibling.
    c = counts["cleared"]
    assert (c["within_D"], c["between"], c["D"], c["S"], c["I"]) == (2, 1, 3, 1, 0)
    assert counts["quiet"] == c and c["overlap_I"] == 1
    assert sum(counts["siblings/"+p]["D"] for p in ("p", "q")) == 2
    assert counts["all"]["overlap_S"] == 1
    groups["I"]["a"] = (1, "inherited", None)
    assert "cleared" not in cache.aggregate(samples, parents, (set(), set()))[1]
    groups["I"].pop("e")
    assert cache.aggregate(samples, parents, (set(), set())) == (1, {})


def test_public_partitions_and_missing_data():
    data = defaultdict(dict)
    for r in cache.read(DATA / "paired.csv"):
        key = r["graph"], r["arms"], r["point"]
        assert r["group"] not in data[key]
        data[key][r["group"]] = r
    assert len(data) == 93
    for (_, arms, _), groups in data.items():
        total = groups["all"]
        if total["pages"] == "0":
            assert total["I"] == "" and len(groups) == 1
            continue
        for name, r in groups.items():
            for arm in arms:
                assert int(r[arm]) == int(r["within_"+arm]) + int(r["between"]) - int(r["overlap_"+arm])
                assert 0 <= int(r[arm]) <= int(r["possible"])
            if name == "cleared":
                assert sum(int(v["D"]) for s, v in groups.items() if s.startswith("siblings/")) == int(r["within_D"])
        for prefix in ("origin/", "width/"):
            for key in ("pages", "possible", *arms):
                assert sum(int(v[key]) for s, v in groups.items() if s.startswith(prefix)) == int(total[key])


def test_independent_observations_and_cost_reconciliation():
    diagnostics = cache.read(DATA / "pressure.csv")
    assert Counter((r["graph"], r["arm"]) for r in diagnostics) == {
        (r["graph"], r["variant"]): int(r["completed"]) for r in cache.read(cache.DATA / "diagnostics.csv")}
    for r in diagnostics:
        assert bool(r["extra"]) == bool(int(r["pages"]))
        assert bool(r["sampled_gib"]) == bool(int(r["samples"]))
    windows = cache.index(cache.read(DATA / "windows.csv"), "graph", "round", "arm", "window")
    assert len(windows) == 54
    for r in cache.read(cache.DATA / "cost.csv"):
        if r["solo"] == "1":
            continue
        k = (r["graph"], r["round"], r["variant"])
        before, after, overlap = (windows[k+(part,)] for part in ("before", "after", "overlap"))
        assert abs(float(before["gib_s"]) + float(after["gib_s"]) - float(r["gib_s"])) < 2e-6
        assert float(overlap["avg_gib"]) == float(r["concurrent_avg_gib"])
