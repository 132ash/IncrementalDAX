"""The two EPCC samples use the same graph labels and different model receipts."""
import csv
import json

import pytest

from evaluation.workloads import agent_provider, view
from evaluation.workloads.runner import main_report
from evaluation.workloads.runner.policy import BRANCH_CAPS, BRANCH_DIR, BRANCH_GPT_DIR, graph_path
from evaluation.workloads.tests.test_entrypoint import cli


def test_gpt_catalog_rejects_existing_flash_graphs_before_publication(tmp_path):
    for path in BRANCH_DIR.glob("*.json"):
        (tmp_path / path.name).symlink_to(path)
    result = cli(tmp_path, "catalog", tmp_path, "--branch-gpt")
    assert result.returncode == 1 and "model" in result.stderr.splitlines()[-1].lower()
    assert not (tmp_path / "digests.csv").exists()


def test_gpt_view_rejects_same_named_flash_inventory(tmp_path, monkeypatch):
    assert BRANCH_GPT_DIR == BRANCH_DIR.with_name("branch-gpt")
    assert all(graph_path(label).parent == BRANCH_DIR for label in BRANCH_CAPS)
    monkeypatch.setattr(view, "BRANCH_GPT_DIR", BRANCH_DIR)
    target = tmp_path / "gpt.html"
    with pytest.raises(ValueError, match="model"):
        view.render(target, branch_gpt=True)
    with pytest.raises(ValueError, match="one graph inventory"):
        view.render(target, branch=True, branch_gpt=True)
    assert not target.exists()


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
