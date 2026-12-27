"""Decision visibility, cost boundaries and safe offline output."""
from xml.etree import ElementTree

import pytest

from evaluation.workloads import view


def example():
    def branch(name, args, parent=None):
        return dict(id=name, parent=parent, save=None if parent else name,
                    ops=[{"kind": "TOOL"}, {"kind": "VERIFY", "status": 0}],
                    arguments=args, inference=dict(model="demo<model>", prompt_tokens=100,
                                                   completion_tokens=10, cost_usd=.0001,
                                                   observed_wait_ns=400_000_000))

    return dict(task="django", strategy="agent-bpo", origin="epcc-tools",
                digest="0"*64, estimated_usd=.002, waves=[
                    {"paths": [branch("cut0", {"focus": "addition"})]},
                    {"paths": [branch(f"s0p{i}", {"index": "exact", "model": "fold"}, "cut0")
                               for i in range(2)]}])


def test_equal_sibling_decisions_remain_visible_and_budget_includes_prior_cost():
    graph = example()
    table = view._agent_details(graph)
    assert "0/1 组候选参数不同" in table
    assert "决策估费 $0.000300" in table and "图预算占用 $0.002000" in table
    assert "demo&lt;model&gt;" in table and table.count("100 / 10") == 3
    graph["waves"][1]["paths"][0]["arguments"]["model"] = "ignore"
    assert "1/1 组候选参数不同" in view._agent_details(graph)
    diagram = ElementTree.fromstring(view.diagram(graph))
    assert len(diagram.findall(".//rect")) == 3 and len(diagram.findall(".//path")) == 2
    labels = [node.text for node in diagram.findall(".//text")]
    assert "检查 1" in labels and "ignore / exact" in labels and "fold / exact" in labels
    assert "核对" in labels and "通过" not in labels


@pytest.mark.parametrize("changed", ["origin", "arguments", "model"])
def test_decision_table_does_not_silently_accept_mixed_graphs(changed):
    graph = example()
    path = graph["waves"][0]["paths"][0]
    if changed == "origin":
        graph["origin"] = "controlled"
    elif changed == "arguments":
        path["arguments"] = {}
    else:
        del path["inference"]["model"]
    with pytest.raises(ValueError):
        view._agent_details(graph)
