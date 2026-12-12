"""Tiny artificial unit fixtures are never imported into the workload registry."""
import copy

import pytest

from build_topologies import cold, expected_topologies, setup_topology, trie
from common import ROOT, action_key, write_json, write_jsonl
from validate_workloads import schema_check, validate_topology


def step(command, index=1, cwd="/testbed"):
    return dict(step_id=index, tool="bash", command=command, cwd=cwd, expected_exit_code=None,
                output_tokens=1, token_source="char_estimated", token_basis="assistant_turn_once",
                source_turn_index=index, source_locator=f"/fixture/{index}", execution={"mode": "bash"})


def trace(*commands):
    return [step(c, i) for i, c in enumerate(commands, 1)]


def test_exact_prefix_only_no_suffix_rejoining():
    traces = {"a": trace("pwd", "echo left", "echo done"), "b": trace("pwd", "echo right", "echo done")}
    tree = trie("unit-fixture", traces)
    assert tree["stats"]["total_steps"] == 6
    assert tree["stats"]["unique_steps"] == 5
    assert tree["stats"]["max_shared_prefix_depth"] == 1
    assert tree["stats"]["branching_nodes"] == 1
    assert tree == trie("unit-fixture", dict(reversed(list(traces.items()))))
    validate_topology(tree, traces)
    schema_check(ROOT, "topology", tree)


def test_prefix_ending_is_not_an_extra_command():
    traces = {"short": trace("pwd"), "long": trace("pwd", "ls")}
    tree = trie("unit-fixture", traces)
    assert len(tree["paths"]["short"]) == 1
    assert tree["stats"]["unique_steps"] == 2
    validate_topology(tree, traces)


def test_no_shell_comment_stripping_or_cwd_merging():
    assert action_key(step("echo '#keep'")) != action_key(step("echo ''"))
    assert action_key(step("cat <<'EOF'\n#data\nEOF")) != action_key(step("cat <<'EOF'\nEOF"))
    assert action_key(step("pwd", cwd="/a")) != action_key(step("pwd", cwd="/b"))
    original = step("  pwd\n")
    assert action_key(original) == action_key(step("pwd"))
    assert original["command"] == "  pwd\n"


@pytest.mark.parametrize("mutation", ["range", "graft", "source", "stats", "cycle"])
def test_fabricated_topology_is_rejected(mutation):
    traces = {"a": trace("pwd", "echo left"), "b": trace("pwd", "echo right")}
    tree = trie("unit-fixture", traces)
    if mutation == "range":
        tree["nodes"][1]["step_range"] = [2, 99]
    elif mutation == "graft":
        tree["paths"]["b"] = tree["paths"]["a"][:]
    elif mutation == "source":
        tree["nodes"][1]["source_refs"].append({"rollout_id": "b", "step_range": [2, 2]})
    elif mutation == "stats":
        tree["stats"]["unique_steps"] = 1
    else:
        tree["nodes"][0]["parent_id"] = tree["nodes"][1]["node_id"]
    with pytest.raises(ValueError):
        validate_topology(tree, traces)


def test_single_trace_never_becomes_parallel_rollouts(tmp_path):
    task = tmp_path / "fixture"
    write_jsonl(task / "trajectories/normalized/a.jsonl", trace("pwd", "ls"))
    write_json(task / "provenance.json", {"trajectories": [{"rollout_id": "a", "split": "public_multi",
        "source_kind": "public_github_repo", "normalized_path": "trajectories/normalized/a.jsonl"}]})
    assert set(expected_topologies(task)) == {"single_trace.json"}


def test_setup_needs_same_real_prefix_and_runtime_evidence():
    traces = {"a": trace("setup a", "test a"), "b": trace("setup b", "test b")}
    assert setup_topology("unit-fixture", traces, {}) is None
    evidence = {"setup_evidence": [{"rollout_id": rid, "validated": True, "step": 1} for rid in traces]}
    assert setup_topology("unit-fixture", traces, evidence) is None


def test_cold_preserves_whole_failed_and_successful_paths():
    traces = {"a": trace("false", "fix", "test"), "b": trace("other fix", "test")}
    tree = cold("unit-fixture", traces)
    assert tree["stats"]["unique_steps"] == tree["stats"]["total_steps"] == 5
    validate_topology(tree, traces)
