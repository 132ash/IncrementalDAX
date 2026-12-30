"""Offline engineering receipts, with no VM or private sample dependencies."""
import json

import pytest

from evaluation.workloads.common.replay import verify_fork as audit


def receipt(folder, *, modern=True):
    graph = dict(task="maven", scope="maven-fork", clock_profile=audit.replay.MAVEN_DIAGNOSTICS)
    raw = dict(exit_code=0, stdout="-rw-r--r-- 1 root root 34 Jan 20 00:17 code\n", stderr="",
               stdout_truncated=False, stderr_truncated=False, shell_state_id="f" * 64)
    op = dict(kind="TOOL", command="private", status=0)
    if modern:
        graph = dict(task="c4", scope="c4-fork", protocol=audit.PROTOCOL,
                     limits=dict(feedback_policy=audit.replay.policy()))
        raw["c4_scripts"] = op["c4_scripts"] = 1
        op["replay_rules"] = ["stdout/listing-date"]
    view = audit.observable(raw, verbatim=True)
    op["expected"] = audit.identity(view)
    op["replay_expected"] = audit.identity(audit.replay.compare_feedback(graph, view))
    raw["stdout"] = raw["stdout"].replace("00:17", "13:41")
    event = dict(kind="TOOL", branch_id="b0p1", event_id=2, index=0)
    row = dict(event=2, branch="b0p1", command=op["command"], actual=raw)
    (folder / "feedback.jsonl").write_text(json.dumps(row) + "\n")
    return graph, {("b0p1", 0): op}, event, row


def test_raw_differences_and_truncated_streams(tmp_path):
    graph, ops, event, row = receipt(tmp_path)
    row["actual"].update(stdout_truncated=True, stdout_bytes=35000, stdout_sha256="b" * 64)
    ops["b0p1", 1] = dict(kind="TOOL", command="private", c4_scripts=1, status=0,
                          expected=audit.identity(audit.observable(row["actual"], verbatim=True)))
    with (tmp_path / "feedback.jsonl").open("a") as out:
        print(json.dumps(dict(row, event=3)), file=out)
    result = dict(events=[event, dict(event, event_id=3, index=1), dict(kind="RELEASE")])
    _, report = audit.feedback(graph, ops, tmp_path, result, 1)
    assert report["exact"] == report["matched_by_rules"] == 1
    assert report["changed_by_rule"] == {"stdout/listing-date": 1}
    assert report["first_raw_difference"] == ["b0p1", 1]
    assert report["truncated_operations"] == [["b0p1", 2]]
    assert report["first_divergence"] is None and "private" not in json.dumps(report)
    # The visible head and tail still match. Only the full digest changes.
    log = tmp_path / "feedback.jsonl"
    log.write_text(log.read_text().replace("b" * 64, "a" * 64))
    with pytest.raises(audit.Divergence) as exc:
        audit.feedback(graph, ops, tmp_path, result, 1)
    assert exc.value.location == dict(replay=1, branch="b0p1", operation=2, reason="feedback")


@pytest.mark.parametrize("change,reason", [({"c4_scripts": 0}, "script_state"), ({"exit_code": 1}, "status"),
                                           ({"stdout": "other private output"}, "rules")])
def test_failure_identifies_completed_sibling_without_exposing_content(tmp_path, change, reason):
    graph, ops, event, row = receipt(tmp_path)
    pending = dict(event, event_id=1, branch_id="b0p0")
    (tmp_path / "failed-events.json").write_text(json.dumps([pending, event]))
    row["actual"].update(change)
    (tmp_path / "feedback.jsonl").write_text(json.dumps(row))
    with pytest.raises(audit.Divergence) as exc:
        audit.feedback(graph, ops, tmp_path, {}, 2)
    assert exc.value.location == dict(replay=2, branch="b0p1", operation=1, reason=reason)


def test_legacy_maven_report_shape(tmp_path):
    graph, ops, event, _ = receipt(tmp_path, modern=False)
    _, report = audit.feedback(graph, ops, tmp_path, dict(events=[event]), 1)
    assert report == dict(feedback=1, different_from_sample=1, changed_operations=[["b0p1", 1]],
                          terminals_passed=0, checks={})
