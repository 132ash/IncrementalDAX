"""Reject provider changes and mixed receipts for same-named branch graphs."""
import csv
import json

import pytest

from evaluation.archive.workloads import branching
from evaluation.workloads.common.sampling import agent_provider
from evaluation.workloads.runner import main_report
from evaluation.workloads.runner.policy import BRANCH_DIR, BRANCH_CAPS
from evaluation.workloads.runner.run import read_graph


def test_provider_change_cannot_relabel_existing_decisions():
    graph = read_graph(BRANCH_DIR / "c4-branch-bpo.json")
    graph["provider"] = dict(agent_provider.branch_config(agent_provider.DEFAULT_MODEL), http_concurrency=4)
    with pytest.raises(ValueError, match="bad sampling receipt"):
        branching.audit(graph)


@pytest.mark.parametrize("index", [0, 1], ids=["flash", "gpt"])
def test_report_selects_one_branch_sample_by_receipt_digest(tmp_path, monkeypatch, index):
    label = "c4-branch-bpo"
    models = [agent_provider.BRANCH_MODEL, agent_provider.DEFAULT_MODEL]
    digests = ["a"*64, "b"*64]
    for field, model, digest in zip(("BRANCH_DIR", "BRANCH_GPT_DIR"), models, digests):
        directory = tmp_path / model
        directory.mkdir()
        (directory / "digests.csv").write_text(f"task,strategy,digest\nc4,branch-bpo,{digest}\n")
        monkeypatch.setattr(main_report, field, directory)

    def inventory(directory, caps, *, model):
        assert directory == tmp_path / models[index] and model == models[index] and caps == BRANCH_CAPS
        return {label: dict(digest=digests[index])}

    def batch(name, arm, **receipt):
        root = tmp_path / name
        folder = root / "replay" / label / arm
        folder.mkdir(parents=True)
        (root / "target.json").write_text("{}")
        receipt.update(variant=arm, backend=main_report.BRANCH_VARIANTS[arm])
        (folder / "result.json").write_text(json.dumps(receipt))
        return root

    monkeypatch.setattr(main_report, "check_inputs", inventory)
    monkeypatch.setattr(main_report, "measure", lambda folder, graph, target, raw: (graph, []))
    startup = batch("startup", "C", status="FAIL")
    first = batch("first", "S", status="PASS", graph_id=digests[index])
    second = batch("second", "C", status="PASS", graph_id=digests[index])
    main_report.report(tmp_path / "out", [startup, first, second])
    with (tmp_path / "out/runs.csv").open() as stream:
        assert [r["digest"] for r in csv.DictReader(stream)] == [digests[index]] * 2
    assert (tmp_path / "out/failures.csv").is_file()
    mixed = batch("mixed", "C", status="PASS", graph_id=digests[1-index])
    with pytest.raises(ValueError, match="mixed"):
        main_report.report(tmp_path / "invalid", [first, mixed])
    unknown = batch("unknown", "S", status="PASS", graph_id="c"*64)
    with pytest.raises(ValueError, match="unknown branch"):
        main_report.report(tmp_path / "invalid", [unknown])
    assert not (tmp_path / "invalid").exists()
