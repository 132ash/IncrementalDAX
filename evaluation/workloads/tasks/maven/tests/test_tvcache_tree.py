"""Use synthetic receipts only. Check the public view as well as its data boundary."""
from html.parser import HTMLParser
import json
import re
from xml.etree import ElementTree

import pytest

from evaluation.workloads.common.graphs.trie import fold
from evaluation.workloads.tasks.maven import deep
from evaluation.workloads.tasks.maven import tvcache_tree as tree
from evaluation.workloads.tasks.maven.prefix_export import export
from evaluation.workloads.tasks.maven.tests.test_prefix_export import RESULT, _trace, batch


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.details, self.targets = {}, set()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        assert tag not in ("img", "link", "iframe", "object", "embed", "form") and "src" not in attributes
        if "href" in attributes:
            assert attributes["href"].startswith("#node-")
            self.targets.add(attributes["href"][1:])
        if tag == "details":
            self.details[attributes["id"]] = int(attributes["data-parent"])


def test_offline_figure_matches_reviewed_tree_and_never_embeds_source(batch):
    target = export(batch, _trace(batch), RESULT)
    output = batch.parent / "tree.html"
    tree.write(target, output)
    document = output.read_text(encoding="utf-8")
    assert document == tree.render(target)
    with pytest.raises(FileExistsError):
        tree.write(target, output)
    assert "原始采样工具数</span><strong>24" in document
    assert "受控验证工具数</span><strong>40" in document
    assert "折叠后回放工具数</span><strong>25" in document
    assert "合并 15 次重复动作" in document and "保存 4 次，恢复 11 次" in document
    assert "@media print" in document and "default-src 'none'" in document
    links = Links()
    links.feed(document)
    assert len(links.details) == 12 and links.targets == links.details.keys()
    svg = ElementTree.fromstring(re.search(r"<svg\b.*?</svg>", document, re.S)[0])
    assert len(svg.findall("path")) == 11
    assert all(links.details["node-" + edge.get("data-to")] for edge in svg.findall("path"))
    forks = [a.get("aria-label") for a in svg.findall("a") if "end" not in a.get("class")]
    assert len(forks) == 4
    assert all(stage in row for stage, row in zip(("解包仓库", "检查 4 个模块", "检查 2 个模块", "安装 JDK"), forks))
    receipt = json.loads((target / "audit/control.json").read_bytes())
    for label, item in zip(forks, receipt["branch_depths"], strict=True):
        assert f'{item["paths"]} 路，深度 {item["depth"]}  ·  {item["children"]} 个子节点' in label
    assert not re.search(r"[a-f0-9]{32}|https?:|url\(|/opt/|/root/|\.json|dir[0-7]|mvn |tar -xf|log4j|"
                         r"command|feedback|inference|fixture|shell_state_id|registration_digest", document)
    assert str(batch) not in document and RESULT not in document


def test_refuse_uncontrolled_or_unapproved_inputs_before_creating_output(batch):
    output = batch.parent / "tree.html"
    with pytest.raises(ValueError, match="expected the Maven module tree"):
        tree.write(batch, output)
    target = export(batch, _trace(batch), RESULT)
    (target / "audit/control.json").write_text("{}")
    with pytest.raises(ValueError, match="unverified Maven prefix"):
        tree.write(target, output)
    assert not output.exists()


def test_staged_tree_separates_donor_positions_from_executed_depth(monkeypatch, tmp_path):
    # Exercise all eight choices with synthetic tools. No dependency on a private batch.
    names = [f"t{i}" for i in range(8)]
    def op(i):
        return dict(kind={33: "ARTIFACT", 34: "VERIFY"}.get(i, "TOOL"), command=f"private-{i}",
                    timeout=900, expected="a"*64, status=int(i == 24))
    paths = [dict(id=name, ops=[op(step) for step in deep.steps(name)]) for name in names]
    roots = [dict(traces=[name], ops=[op(1)] * (34 if name == deep.DONOR else 3)) for name in names]
    graph = dict(control=dict(profile=deep.PROFILE), waves=fold(paths))
    monkeypatch.setattr(tree, "approved", lambda base, scope: ("tv", "bpo", "patr"))
    monkeypatch.setattr(tree, "read_graph", lambda _: graph)
    monkeypatch.setattr(tree.maven_prefix, "original", lambda _: dict(waves=[dict(paths=roots)]))
    document = tree.render(tmp_path)
    assert "原始采样工具数</span><strong>55" in document and "t4 原有 34 次" in document
    assert "maven-t4-stages-v2" in document and "4　→　19、20　→　28、29、29、30" in document
    assert "受控验证工具数</span><strong>244" in document and "折叠后回放工具数</span><strong>85" in document
    assert "合并 159 次重复动作" in document and "恢复 14 次" in document
    assert "private-" not in document and "a"*64 not in document
    svg = ElementTree.fromstring(re.search(r"<svg\b.*?</svg>", document, re.S)[0])
    labels = [a.get("aria-label") for a in svg.findall("a")]
    assert len(labels) == 15 and len(svg.findall("path")) == 14
    assert [int(re.search(r"深度 (\d+)", label)[1]) for label in labels] == [
        4, 20, 19, 30, 29, 29, 28, 31, 32, 30, 31, 30, 31, 29, 30]
    for i, title in enumerate(("POM 摘要", "插件检查", "原型试跑")):
        for action in ("保留", "跳过"):
            assert sum(action + title in label for label in labels) == 2**i
