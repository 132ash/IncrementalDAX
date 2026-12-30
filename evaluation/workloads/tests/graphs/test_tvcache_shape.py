"""Structure selection is independent of replay cost and page-cache results."""
import pytest

from evaluation.workloads.common.graphs.tvcache_shape import measure, report


def node(name, parent, traces, *commands, role="inspect"):
    ops = [dict(kind="TOOL", command=c, role=role, status=0, stdin="", timeout=900, expected="digest")
           for c in commands] or [dict(kind="ARTIFACT", command="digest")]
    return dict(id=name, parent=parent, traces=list(traces), ops=ops)


PACK = "cd /app && python3 compress.py /app/c4_sample /app/pack"


def nested_tree(execution=PACK):
    return [
        dict(paths=[node("a", None, "0123", "setup", "inspect"), node("b", None, "4567", "other")]),
        dict(paths=[node("c", "a", "012", execution, role="attempt"),
                    node("d", "a", "3", "inspect tools", "edit", "build", "check")]),
        dict(paths=[node("e", "c", "01", "check"), node("f", "c", "2", "write")]),
        dict(paths=[node("g", "e", "0", "python3 decompress.py /app/pack", "validate", role="attempt"),
                    node("h", "e", "1", "python3 validate.py /app/pack", role="attempt")]),
    ]


def test_nested_tree_counts_logical_pairs_and_cumulative_depths():
    waves = nested_tree()
    assert measure(waves, task="c4") == dict(
        roots=2, traces=8, covered=4, nested=True, fork_depths=[2, 3, 4],
        pairs_by_depth={0: 16, 1: 6, 2: 3, 3: 2, 4: 1},
        tools_by_trace=dict(zip("01234567", [6, 5, 4, 6, 1, 1, 1, 1])),
        early_forks=[dict(node="a", depth=2,
                          branches=[dict(node="c", traces=["0"]), dict(node="d", traces=["3"])])],
        deep_forks=[dict(node="e", depth=4, execution_depth=3,
                         branches=[dict(node="g", traces=["0"]), dict(node="h", traces=["1"])])],
        meets_target=True)
    waves[0]["paths"][1]["traces"].append("8")
    assert not measure(waves, task="c4")["meets_target"]


def test_early_cut_needs_two_branches_in_the_first_third_before_any_real_invocation():
    waves = nested_tree()
    waves[1]["paths"][1]["ops"][0]["command"] = "set -e; true"
    assert not measure(waves, task="c4")["early_forks"]
    waves = nested_tree()
    waves[1]["paths"][1]["ops"].pop()  # 2 of 5 on the second branch, just past one third
    result = measure(waves, task="c4")
    assert result["deep_forks"] and not result["early_forks"] and not result["meets_target"]

    for task, command in [("c4", PACK), ("maven", "mvn -o compile")]:
        waves = nested_tree(command)
        # A failed invocation is already past the early window, even if the next one succeeds.
        waves[0]["paths"][0]["ops"][0].update(command=command, role="attempt", status=1)
        result = measure(waves, task=task)
        assert result["deep_forks"] and not result["early_forks"] and not result["meets_target"]


def test_deep_cut_needs_half_of_each_witness_path_and_two_real_attempts():
    waves = nested_tree()
    ops = waves[-1]["paths"][1]["ops"]
    ops.extend(node("extra", None, "", "edit", "test", "repair")["ops"])
    ops.append(dict(kind="VERIFY"))
    assert measure(waves, task="c4")["meets_target"]  # 4 of 8 TOOLs
    ops.insert(1, ops[1])
    assert not measure(waves, task="c4")["meets_target"]  # 4 of 9, only one branch qualifies
    ops.pop(1)
    for change in (dict(role="inspect"), dict(command="echo done"), dict(command="set -e; true"),
                   dict(command="cat build.log"), dict(command="set -e; python3  decompress.py /app/pack # same")):
        ops[0] = dict(ops[0], role="attempt") | change
        assert not measure(waves, task="c4")["deep_forks"]


def test_shared_probes_and_failed_or_sample_packing_are_shallow():
    graph = dict(strategy="rollout-tvcache", layout="offline", digests_only=True, task="c4", input={},
                 digest="original", registration_digest="batch", waves=nested_tree("python3 -m py_compile compress.py"))
    for command, role, status in [(PACK, "prepare", 0), (PACK, "attempt", 1),
                                  (PACK.replace("c4_sample", "subset"), "attempt", 0),
                                  ("cat <<EOF\n" + PACK + "\nEOF", "attempt", 0)]:
        waves = nested_tree(command)
        waves[1]["paths"][0]["ops"][0].update(role=role, status=status)
        result = report(graph, dict(graph, waves=waves, control=dict(base_digest="original")))
        for key in ("natural", "controlled"):
            assert result[key]["fork_depths"] == [2, 3, 4]
            assert not result[key]["meets_target"]


def test_maven_needs_a_shared_build_or_run():
    waves = nested_tree("mvn -o compile")
    waves[-1]["paths"][0]["ops"][0]["command"] = "set -e\njavac Smoke.java && java Smoke"
    waves[-1]["paths"][1]["ops"][0]["command"] = "( set -euo pipefail\ncat > smoke.sh <<'EOF'\njava Main\nEOF\n)"
    assert measure(waves, task="maven")["meets_target"]
    for probe in ("mvn -version", "javac --version", "cat build.log"):
        assert not measure(nested_tree(probe), task="maven")["meets_target"]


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
    with pytest.raises(ValueError, match="changed logical"):
        report(graph, dict(graph, control=dict(base_digest="original"),
                           waves=[dict(paths=graph["waves"][0]["paths"][1:])]))
