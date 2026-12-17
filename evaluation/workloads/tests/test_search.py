"""Exercise search selection, frozen graph validation and source release."""
import copy
import os
import pytest
from evaluation.workloads.runner.engine import graph_id, observable, validate
from evaluation.workloads.inputs import workload
from evaluation.workloads.online import Cache
from evaluation.workloads.runner.residency import advise
from evaluation.workloads.search import select
from evaluation.workloads.runner.events import identity


def feedback(text):
    return dict(stdout=text, stderr="", exit_code=0, shell_state_id="a" * 64)


def test_feedback():
    def view(text):
        return observable(feedback(text))

    for line in (
        "Ran 39 tests in 1.30s",
        "1 failed, 2 deselected in 1.30s",
        "test result: ok. 2 passed; finished in 1.30s",
    ):
        assert view(line) == view(line.replace("1.30s", "0.04s"))
    assert view("value in 1.30s") != view("value in 0.04s")
    assert view("1 failed in 1.30s") != view("2 failed in 1.30s")
    assert view("assert 0x47") != view("assert 0x48")
    assert view("a") != observable(dict(feedback("a"), exit_code=1))


def test_patr():
    assert select([1, 0, 3, 2], 4) == [1, 0, 2, 1]
    assert select([2, 2, 2, 2], 4) == [2, 1, 1, 0]
    assert select([0, 0], 4) == [0, 0]
    assert max(select([3] * 8, 8)) == 2


def test_cache():
    root = workload("django")["input_digest"]
    c = Cache(root, ["a", "b"], 1, 256)
    result = feedback("ok")
    assert c.remember(root, "a", result, 10, "cut1") is None
    first = c.lookup(root, ["a"])
    assert not c.lookup(first.key, ["a"]) and not c.lookup(root, ["a", "b"])
    assert c.remember(first.key, "b", result, 18, "cut2") == "cut1"
    second = c.lookup(first.key, ["b"])
    assert c.restore([first]) == (None, [first])
    assert c.restore([first, second]) == ("cut2", [])
    assert not c.lookup(workload("ruff")["input_digest"], ["a"])
    with pytest.raises(ValueError):
        c.remember(root, "c", result, 90, "foreign")


def test_frozen():
    first = dict(id="root", parent=None, save="root", ops=[])
    result = observable(feedback("ok"))
    op = dict(kind="TOOL", feedback=result, expected=identity(result))
    child = dict(id="child", parent="root", save=None, ops=[op])
    graph = dict(
        capacity=1,
        schema=1,
        waves=[dict(paths=[first], release=[]), dict(paths=[child], release=["root"])],
    )
    graph["digest"] = graph_id(graph)
    assert validate(graph) == 1
    corrupt = copy.deepcopy(graph)
    corrupt["waves"][0]["release"] = ["root"]
    for bad in (corrupt, graph):
        if bad is graph:
            result["exit_code"] = 1
        bad["digest"] = graph_id(bad)
        with pytest.raises(ValueError):
            validate(bad)


def test_release_is_advisory(tmp_path, monkeypatch):
    from evaluation.workloads.runner import residency

    path = tmp_path / "layer"
    path.write_bytes(b"x" * 4096)
    calls = []
    monkeypatch.setattr(os, "posix_fadvise", lambda *args: calls.append(args))
    with path.open("rb") as f:
        for state in (
            None,
            dict(resident=1, dirty=1, writeback=0),
            dict(resident=1, dirty=0, writeback=1),
        ):
            monkeypatch.setattr(residency, "cache_state", lambda _, state=state: state)
            assert not advise(f.fileno(), True)["eligible_pages"]
            assert not calls
        monkeypatch.setattr(residency, "cache_state", lambda _: dict(resident=1, dirty=0, writeback=0))
        assert advise(f.fileno(), False)["decrease_pages"] == 0 and not calls
        assert advise(f.fileno(), True)["decrease_pages"] == 0 and len(calls) == 1
    assert path.read_bytes() == b"x" * 4096
