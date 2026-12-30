"""Structure selection is independent of replay cost and page-cache results."""
import pytest

from evaluation.workloads.common.graphs.tvcache_shape import measure, report


def node(name, parent, traces, *commands):
    ops = [dict(kind="TOOL", command=c) for c in commands] or [dict(kind="ARTIFACT", command="digest")]
    return dict(id=name, parent=parent, traces=list(traces), ops=ops)


def test_nested_tree_counts_logical_pairs_and_cumulative_depths():
    waves = [
        dict(paths=[node("a", None, "0123", "setup", "inspect"), node("b", None, "4567", "other")]),
        dict(paths=[node("c", "a", "012", "prepare"), node("d", "a", "3", "build")]),
        dict(paths=[node("e", "c", "01", "check"), node("f", "c", "2", "write")]),
        dict(paths=[node("g", "e", "0", "first"), node("h", "e", "1", "second")]),
    ]
    assert measure(waves) == dict(roots=2, traces=8, covered=4, nested=True, fork_depths=[2, 3, 4],
                                  pairs_by_depth={0: 16, 1: 6, 2: 3, 3: 2, 4: 1}, meets_target=True)
    waves[0]["paths"][1]["traces"].append("8")
    assert not measure(waves)["meets_target"]


def test_terminal_feedback_and_separate_stars_do_not_make_a_nested_tree():
    roots, branches = [], []
    for i in range(3):
        ids = str(2 * i) + str(2 * i + 1)
        roots.append(node(i, None, ids, *["inspect" + str(i)] * (i + 1)))
        branches.extend([node(ids[0], i, ids[0], "first"), node(ids[1], i, ids[1], "second")])
    roots.append(node(3, None, "67", "inspect3"))
    branches.extend([node("6", 3, "6"), node("7", 3, "7", "continue")])
    for ops in ([], ["continue"]):
        branches[-2] = node("6", 3, "6", *ops)
        result = measure([dict(paths=roots), dict(paths=branches)])
        assert result["fork_depths"] == [1, 2, 3] and result["covered"] == 6
        assert not result["nested"] and not result["meets_target"]


def test_natural_and_controlled_graphs_must_be_paired():
    graph = dict(strategy="rollout-tvcache", layout="offline", digests_only=True, task="c4", input={},
                 digest="original", registration_digest="batch",
                 waves=[dict(paths=[node(i, None, str(i), str(i)) for i in range(8)])])
    assert report(graph)["natural"]["pairs_by_depth"] == {0: 28}
    with pytest.raises(ValueError, match="not derived"):
        report(graph, dict(graph, control=dict(base_digest="another")))
