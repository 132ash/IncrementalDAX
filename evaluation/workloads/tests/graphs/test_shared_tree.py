"""Exact TVCache reuse and targeted sampling without any model calls."""
from copy import deepcopy
import json

import pytest

from evaluation.workloads.common.graphs import shared_tree as tree, trie
from evaluation.workloads.common.graphs.tvcache_shape import measure, report
from evaluation.workloads.common.sampling.flash import SHARED_SCHEDULE
from evaluation.workloads.runner.events import identity
from evaluation.workloads.tasks.c4.frontier import empty_evidence


PACK = "python3 compress.py /app/c4_sample /app/pack"
RESTORE = "python3 decompress.py /app/pack"
START = ["pwd", "stat /app/c4_sample"]
READY = START + ["find /app/c4_sample", PACK]
DECODE = READY + ["python3 repair.py", "cat decoder.log"]


def path(name, commands):
    def op(kind, command):
        return dict(kind=kind, command=command, stdin="", timeout=900, status=0, expected=identity(command))

    tools, shards = [], False
    for command in commands:
        evidence = empty_evidence()
        if command == PACK:
            shards = True
            evidence.update(pack="ok", layout=dict(files=1, bytes=128, max_entries=1, max_bytes=128))
        if command == RESTORE:
            shards = False
            evidence["restore"] = True
        evidence.update(shards=shards, decoder=command == "python3 repair.py")
        role = "attempt" if command.startswith("python3") else "inspect"
        tools.append(dict(op("TOOL", command), role=role, c4_frontier=evidence))
    return dict(id=name, ops=tools + [op("ARTIFACT", "digest"), op("VERIFY", "check")])


def pool():
    return [path("extra", START + ["du /app/c4_sample", "python3 other.py", PACK, RESTORE]),
            path("b0", READY + ["python3 check.py", "python3 fix.py", RESTORE, "ls", "stat decoder.log"]),
            path("b1", DECODE + [RESTORE, "python3 compare.py", "ls"]),
            path("patr", DECODE + ["python3 validate.py", RESTORE, "ls"])]


def test_complete_paths_share_exact_ancestors_and_release_after_four_concurrent_restores():
    paths = pool()
    result = tree.plan(reversed(paths))
    assert result["request"] is None and result["sources"] == ["b0", "b1", "extra", "patr"]
    waves, shape = result["waves"], result["shape"]
    assert shape["meets_target"] and shape["fork_depths"] == [2, 4, 6]
    assert shape["pairs_by_depth"] == {"2": 3, "4": 2, "6": 1}
    assert [len(w["paths"]) for w in waves] == [1, 1, 1, 4]
    parents = [w["paths"][0]["id"] for w in waves[:3]]
    assert [w["release"] for w in waves] == [[], [], [], parents]
    assert [p["parent"] for p in waves[-1]["paths"]] == [*parents, parents[-1]]
    assert tree.expand(waves) == [dict(id=f"t{i}", ops=p["ops"])
                                  for i, p in enumerate(sorted(paths, key=lambda p: p["id"]))]
    tree.audit(paths, json.loads(json.dumps(result)))
    graph = dict(task="c4", strategy="rollout-tvcache", digests_only=True, layout="offline",
                 digest="shared", sources=result["sources"], waves=waves, schedule=SHARED_SCHEDULE, requests=[])
    assert report(graph)["shared"] == dict(digest="shared", sources=result["sources"], supplements=0, **shape)
    with pytest.raises(ValueError, match="four-source"):
        report(graph, graph)
    corrupt = deepcopy(waves)
    corrupt[1]["release"] = [parents[0]]
    with pytest.raises(ValueError, match="schedule"):
        tree.expand(corrupt)
    waves[-1]["paths"][1]["ops"][0]["expected"] = identity("another result")
    with pytest.raises(ValueError, match="selection"):
        tree.audit(paths, result)


def test_balanced_tree_with_three_depths_is_not_a_four_leaf_comb():
    paths = pool()
    paths[1] = path("b0", START + ["du /app/c4_sample", "python3 other.py",
                                   "python3 measure.py", PACK, RESTORE])
    # Split at 2 then at 4 and 6, with two leaves under each first child.
    balanced = trie.fold(paths)
    assert measure(balanced, task="c4")["meets_target"]
    assert not tree.plan(paths)["sources"]
    with pytest.raises(ValueError, match="nested"):
        tree.fold(paths)


def test_early_witness_can_belong_to_the_middle_sibling_and_selection_prefers_real_solve_changes():
    paths = pool()
    paths[0] = path("extra", READY[:3] + ["python3 edit.py", PACK, RESTORE, "ls", "ls /tmp", "stat log"])
    for p in paths[2:]:
        p["ops"].pop(-3)
    # Early split after three TOOLs. Only b0 reaches nine TOOLs under its child.
    result = tree.plan(paths)
    assert result["shape"]["early_forks"][0]["depth"] == 3
    assert result["shape"]["tools_by_trace"] == {"t0": 9, "t1": 8, "t2": 9, "t3": 8}

    paths = pool()
    # Same solve as b0, different inspection and lexically earlier id.
    alternative = path("a", START + ["du /app"] + [o["command"] for o in paths[1]["ops"][3:-2]])
    assert tree.plan([alternative, *paths])["sources"] == ["b0", "b1", "extra", "patr"]


def test_normalized_feedback_and_deleting_one_action_cannot_create_shared_paths():
    paths = pool()
    for p in paths:
        p["ops"][0]["replay_expected"] = identity("normalized")
    paths[0]["ops"][0]["expected"] = identity("other raw observation")
    assert not tree.plan(paths)["sources"]
    paths = pool()
    paths[-1] = path("patr", DECODE + ["python3 validate.py", RESTORE, "python3 compare.py", "ls"])
    assert not tree.plan(paths)["sources"]
    with pytest.raises(ValueError, match="duplicate"):
        tree.plan(paths + paths[:1])
    paths[-1]["ops"].pop()
    with pytest.raises(ValueError, match="complete"):
        tree.plan(paths)


@pytest.mark.parametrize("missing,reason", [(0, "early"), (1, "middle"), (3, "deep")])
def test_one_missing_split_requests_only_its_parent_and_never_retries_it(missing, reason):
    paths = pool()
    paths.pop(missing)
    result = tree.plan(paths)
    request = result["request"]
    assert not result["sources"] and request["reason"] == reason
    donor = next(p for p in paths if p["id"] == request["source"])
    prefix = donor["ops"][:request["depth"]]
    assert request["prefix_digest"] == identity(prefix)
    again = tree.plan(paths, attempts=[request])["request"]
    assert again is None or again["prefix_digest"] != request["prefix_digest"]
    with pytest.raises(ValueError, match="selection"):
        tree.audit(paths, result, attempts=[request])
    # Only a real divergent suffix can complete the graph.
    commands = [o["command"] for o in prefix] + ["python3 alternate.py"]
    extra = path("new", commands + ([] if PACK in commands else [PACK]) + [RESTORE])
    assert tree.plan([*paths, extra])["shape"]["meets_target"]


def test_c4_requires_live_inherited_shards_and_root_fallback_is_bounded():
    paths = pool()
    for p in paths[-2:]:
        p["ops"][5]["c4_frontier"]["shards"] = False
        for op in p["ops"][6:-2]:
            op["c4_frontier"]["shards"] = False
    assert not tree.plan(paths)["sources"]
    short = [path("short", ["pwd", "python3 small.py"])]
    root = tree.plan(short)["request"]
    assert root == dict(reason="root", source=None, depth=0, prefix_digest=identity([]))
    assert tree.plan(short, attempts=[root])["request"] is None
