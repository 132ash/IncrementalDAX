"""Offline branch view. Count physical replay separately from logical decisions."""
from xml.etree import ElementTree

import pytest

from evaluation.workloads import branch_view, branching, trie, view
from evaluation.workloads.tests.test_offline_trie import trace


@pytest.mark.parametrize("task,comparison", [("c4", False), ("c4", True), ("django", True)])
def test_guided_tv_traces_map_to_replay_segments(tmp_path, monkeypatch, task, comparison):
    graph = dict(task=task, strategy="branch-tvcache", estimated_usd=.003, digest="a"*64, turns={})
    if comparison:
        graph["comparison"] = True
    paths = []
    jobs = next(branching.schedule(graph["strategy"], comparison=comparison))
    for i, (name, _, steps) in enumerate(jobs):
        turns = []
        for step in steps:
            if step.fixed is not None:
                turns.append(dict(arguments=branching.fixed(task, step)))
                continue
            previous = turns[-1]["arguments"]
            allowed = branching.options(task, step, previous)
            turn = dict(inference=dict(model="demo<model>"))
            if step.menu:
                # Five traces choose the first option. Three on the other
                # side share a third action, splitting at their first trial.
                turn["arguments"] = allowed[int(i >= 5)]
            elif step.kind == "solve":
                if task == "c4":
                    args = dict(family=(allowed or ["greedy"])[0], cap_mib=12)
                else:
                    args = (allowed or [dict(index="exact", model="fold")])[0]
                turn.update(arguments=args, score=123)
                if step.challenge:
                    assert args != previous
            else:
                turn["arguments"] = dict(layout="split") if task == "c4" else dict(focus="tests")
            turns.append(turn)
        graph["turns"][name] = turns
        paths.append(trace(i, *(str(t["arguments"]) for t in turns)))
    graph["waves"] = trie.fold(paths)
    nodes = [p for wave in graph["waves"] for p in wave["paths"]]
    calls = sum(op["kind"] == "TOOL" for p in nodes for op in p["ops"])
    logical = sum(len(steps) for _, _, steps in jobs)
    fixed = sum(step.fixed is not None for _, _, steps in jobs for step in steps)
    actions, details = branch_view.describe(graph)
    assert sum(map(len, actions.values())) == calls
    assert f"{logical-fixed} 次模型选择" in details and "demo&lt;model&gt;" in details
    assert details.count("<td>固定</td>") == fixed
    assert details.count("<td>n0</td>") == len(actions["n0"]) * len(jobs)
    tree = ElementTree.fromstring(view.diagram(graph))
    assert len(tree.findall(".//rect")) == len(nodes) and len(tree.findall(".//path")) == len(nodes)-1
    labels = [node.text for node in tree.findall(".//text")]
    assert "n0 · 共享 8 路 · 保存 → 2 路" in labels
    if comparison:
        assert [len(w["paths"]) for w in graph["waves"]] == [1, 2, 5, 4]
        assert details.count("<td>二选一</td>") == details.count("<td>对照3</td>") == len(jobs)
        assert any("对照3" in label for label in labels)
    else:
        assert "<td>t7</td><td>n10</td><td>求解3</td>" in details
        assert "n10 · t7 · 终局" in labels and "对照3" not in details

    def inventory(directory, caps, *, model):
        assert model == view.BRANCH_MODEL
        assert directory == view.BRANCH_DIR and caps == view.BRANCH_CAPS
        return {task+"-branch-tvcache": graph}

    monkeypatch.setattr(view, "check_inputs", inventory)
    monkeypatch.setattr(view, "quality", lambda g: dict(calls=calls, scores=0, saves=0, forks=0, depth=0))
    target = tmp_path / "view.html"
    view.render(target, branch=True)
    html = target.read_text()
    assert f"8 条独立轨迹共 {logical} 次逻辑工具调用" in html and f"{calls} 次工具调用" in html
    assert ("第二步由模型二选一" in html) == comparison
    assert "缓存命中" not in html and "<script" not in html
    with pytest.raises(ValueError):
        view.render(target, agent=True, branch=True)
    graph["turns"].pop("t7")
    with pytest.raises(ValueError, match="unmapped"):
        branch_view.describe(graph)


@pytest.mark.parametrize("policy", ["branch-patr", "branch-bpo"])
def test_cut_successors_and_ranked_frontier(policy):
    graph = dict(task="django", strategy=policy, estimated_usd=.003, digest="b"*64, turns={}, waves=[])
    schedule = branching.schedule(policy)
    jobs = next(schedule)
    for generation in range(5):
        paths = []
        for i, (name, parent, steps) in enumerate(jobs):
            turns = []
            for step in steps:
                turn = dict(inference=dict(model="demo"), arguments=dict(focus="removal"))
                if step.kind == "solve":
                    turn.update(arguments=dict(model="fold", index="exact"), score=100-i)
                turns.append(turn)
            graph["turns"][name] = turns
            paths.append(dict(id=name, parent=parent, ops=[dict(kind="TOOL") for _ in turns]))
        counts = branching.selection(policy, generation, jobs, graph["turns"])
        for path, count in zip(paths, counts):
            path["decision"] = branching.verdict(policy, generation, count)
        graph["waves"].append(dict(paths=paths))
        try:
            jobs = schedule.send(counts)
        except StopIteration:
            break
    tree = ElementTree.fromstring(view.diagram(graph))
    labels = [node.text for node in tree.findall(".//text")]
    if policy == "branch-patr":
        assert "g0p0 · 扩展 → 2 路" in labels and "g0p3 · 剪枝" in labels
        assert "g0p2 · 继续 → 1 路" in labels and "评分 98" in labels
        assert len(tree.findall(".//path")) == 12
    else:
        assert "cut1 · 保存 → 3 路" in labels and "trunk · 终局" in labels
        assert len(tree.findall(".//path")) == 9 and "… 中间 3 步 …" in labels
