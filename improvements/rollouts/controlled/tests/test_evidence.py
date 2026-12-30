"""Logical bytes count reads across VM boundaries, not all solve traffic."""
import pytest

from improvements.rollouts.controlled.gpt.scripts.evidence import M, accesses


def test_forks_keep_distinct_release_histories():
    def path(name, parent, save, *kinds):
        return dict(id=name, parent=parent, save=save, ops=[dict(kind=k) for k in kinds])

    graph = dict(task="c4", waves=[
        dict(paths=[path("root", None, True, "TOOL")]),
        dict(paths=[path("a", "root", True, "TOOL", "TOOL", "SCORE"),
                    path("b", "root", False, "TOOL", "SCORE")]),
        dict(paths=[path("c", "a", False, "TOOL", "SCORE", "TOOL", "SCORE")]),
    ])
    tools = {("root", 0): [0, 1, 9*M, M], ("a", 0): [1, 1, 8*M, 2*M],
             ("a", 1): [1, 3*M], ("b", 0): [1, M], ("c", 0): [1, 3*M], ("c", 2): [1, 3*M]}
    assert accesses(graph, tools) == dict(saved_releases=2, cross_vm_uses=6, multihop_uses=2,
                                          saved_body_mib=20, selected_body_mib=3, cross_vm_logical_mib=8)
    tools["b", 0] = [1, 3*M]
    with pytest.raises(ValueError, match="wrong solve payload"):
        accesses(graph, tools)
