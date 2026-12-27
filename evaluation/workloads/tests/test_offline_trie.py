"""Offline prefix reuse, exact recovery, and checkpoint ownership."""

import pytest

from evaluation.workloads.runner.events import identity
from evaluation.workloads.trie import expand, fold


def trace(i, *commands):
    def op(kind, command):
        return dict(kind=kind, command=command, timeout=900, status=0, expected=identity(command))

    return dict(id=f"t{i}", ops=[*(op("TOOL", x) for x in commands),
                               op("ARTIFACT", "digest"), op("VERIFY", "check")])


def test_eight_samples_nested_forks_and_no_suffix_join():
    paths = [trace(i, "shared", "shared2", f"layout{i // 4}", f"algo{i // 2}", f"trial{i % 2}")
             for i in range(8)]
    waves = fold(paths[::-1])
    assert [len(w["paths"]) for w in waves] == [1, 2, 4, 8]
    assert [w["release"] for w in waves] == [[], ["n0"], ["n1", "n2"], ["n3", "n4", "n5", "n6"]]
    assert [o["command"] for o in waves[0]["paths"][0]["ops"]] == ["shared", "shared2"]
    assert all(p["save"] is None for p in waves[-1]["paths"])
    assert expand(waves) == paths


def test_shared_terminal_preserves_multiplicity_and_ignores_inference():
    paths = [trace(i, "start", "finish") for i in range(2)]
    for i, path in enumerate(paths):
        path["ops"].insert(1, dict(kind="WAIT", request_id=f"r{i}", ns=1+i))
    wave, = fold(paths)
    leaf, = wave["paths"]
    assert leaf["traces"] == ["t0", "t1"] and leaf["save"] is None
    assert expand([wave]) == [trace(i, "start", "finish") for i in range(2)]
    assert paths[0]["ops"][1]["kind"] == "WAIT"


@pytest.mark.parametrize("changed", [dict(expected=identity("different feedback")), dict(timeout=30),
                                     dict(stdin="anything"), dict(kind="SCORE"), dict(status=1)])
def test_first_action_or_observation_mismatch_needs_separate_roots(changed):
    paths = [trace(i, "start", "same") for i in range(2)]
    paths[0]["ops"][0].update(changed)
    wave, = fold(paths)
    assert [p["parent"] for p in wave["paths"]] == [None, None]
    assert expand([wave]) == paths


def test_unbalanced_depth_and_schedule_tampering():
    paths = [trace(0, "a", "b"), trace(1, "a", "c", "d"), trace(2, "a", "c", "e")]
    waves = fold(paths)
    assert [p["save"] for p in waves[1]["paths"]] == [None, "n2"]
    assert expand(waves) == paths
    waves[-1]["release"].clear()
    with pytest.raises(ValueError, match="schedule"):
        expand(waves)


def test_missing_observations_and_duplicate_ids_rejected():
    path = trace(0, "a")
    with pytest.raises(ValueError, match="duplicate"):
        fold([path, path])
    del path["ops"][0]["expected"]
    with pytest.raises(ValueError, match="operation"):
        fold([path])
    path["ops"].pop()
    with pytest.raises(ValueError, match="incomplete"):
        fold([path])
