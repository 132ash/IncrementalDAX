"""Public rollouts must stay usable without copying VM stdout or changing a frozen tree."""
from hashlib import sha256
import json

import pytest

from evaluation.workloads.common.graphs import corpus


def test_public_trace_keeps_failed_command_and_omits_terminal_output(tmp_path):
    op = dict(kind="TOOL", command="false", stdin="", timeout=3, expected="hash",
              feedback=dict(exit_code=1, timed_out=False, stdout="private", stderr="private"))
    wait = dict(kind="WAIT", turn=0, ns=5, request_id="private")
    branch = dict(id="natural", parent=None, save=None, ops=[wait, op])
    data = corpus.public_trace(dict(waves=[dict(paths=[branch])]))
    assert b"private" not in data
    first, second = map(json.loads, data.splitlines())
    assert first["kind"] == "WAIT" and first["ns"] == 5
    assert second["status"] == 1 and second["command"] == "false" and second["index"] == 2
    path = tmp_path / "test.jsonl"
    path.write_bytes(data)
    record = dict(sample_digest="a", digest="b", trace_sha256=sha256(data).hexdigest())
    frozen_op = {k: v for k, v in op.items() if k != "feedback"}
    frozen_op["status"] = 1
    graph = dict(sample_digest="a", digest="b", strategy="rollout-bpo",
                 waves=[dict(paths=[dict(branch, ops=[frozen_op])])])
    assert corpus.verify_trace(path, graph, record, False) == 1
    frozen_op["command"] = "true"
    with pytest.raises(ValueError, match="changed operation"):
        corpus.verify_trace(path, graph, record, False)


def test_controlled_tree_is_bound_to_exact_source_and_preserves_natural_waves():
    source = dict(digest="natural", waves=[1])
    delta = dict(digest="controlled", waves=[2], control=dict(base_digest="natural"))
    tree = corpus.restore_tree(source, delta)
    assert tree["control"]["original_waves"] == [1] and tree["waves"] == [2]
    assert source["waves"] == [1] and "original_waves" not in delta["control"]
    with pytest.raises(ValueError, match="wrong controlled tree source"):
        corpus.restore_tree(dict(source, digest="other"), delta)
    with pytest.raises(ValueError, match="wrong controlled tree source"):
        corpus.restore_tree(source, dict(delta, control=tree["control"]))
