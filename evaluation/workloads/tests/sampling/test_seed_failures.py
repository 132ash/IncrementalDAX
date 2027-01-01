"""Interrupted BPO runs keep the source decision separate from its actual dispatch."""
import pytest

from evaluation.workloads.common.graphs.sampling import _failed_references
from evaluation.workloads.common.replay.replay import policy
from evaluation.workloads.common.sampling import derived, design, flash, shared
from evaluation.workloads.runner.events import identity


def test_archived_clock_scope_and_changed_source_cannot_start(tmp_path):
    from evaluation.workloads.common.graphs.rollout_inventory import register

    with pytest.raises(ValueError, match=derived.PYTEST_SCOPE):
        register(tmp_path, pilot="xarrayclean-derived-bpo", design=True)
    (tmp_path / "source.json").write_text("{}")
    with pytest.raises(ValueError, match="source receipt"):
        register(tmp_path, pilot=derived.PYTEST_SCOPE, design=True)
    assert not (tmp_path / "flash-registration.json").exists()


def tool(text):
    view = dict(stdout=text, stderr="", exit_code=0, signal=None, shell_state_id="a" * 64,
                timed_out=False, stdout_truncated=False, stderr_truncated=False)
    return dict(kind="TOOL", command="pytest -q", role="inspect", expected=identity(view),
                timeout=900, stdin="", feedback=view)


def turn(donor, i):
    return dict(stage=1, hint=None, adopt=False, role=donor["ops"][i].get("role", "submit"),
                reuse=shared.reference(donor, i))


def test_failed_derived_bpo_binds_seed_dispatch_and_checked_trunk(tmp_path, monkeypatch):
    folder = tmp_path / "upstream/failed/xarrayclean-rollout-bpo-1"
    raw = dict(task="xarrayclean", scope="xarrayclean-derived-bpo", schedule=flash.DESIGNED,
               strategy=shared.BPO, protocol=flash.PROTOCOL, donors={}, waves=[],
               limits=dict(prefix=flash.TOOL_PREFIX, feedback_policy=policy(schedule=flash.DESIGNED, task="xarrayclean")))
    fixed = [dict(kind=k, expected=identity(k)) for k in ("ARTIFACT", "VERIFY")]
    seed = dict(id="seed", ops=[dict(kind="TOOL", role="inspect", command="pytest", expected=identity(i))
                                for i in range(2)] + fixed)

    def load(base, graph):
        assert base == tmp_path and graph is raw
        return seed

    monkeypatch.setattr(derived, "load", load)
    monkeypatch.setattr(derived, "edit", lambda task, n, cmd: cmd + " -q" if n == 1 else cmd)
    natural = dict(id="natural", parent=None, ops=[tool("1 passed in 1.50s\n"), dict(tool("ok"), command="pytest")])
    reference = dict(id="natural", ops=shared.canonical_ops(raw, natural) + fixed)
    monkeypatch.setattr(design, "natural", lambda graph: reference)
    trunk = dict(id="trunk0", parent=None, ops=[tool("1 passed in 2.25s\n")])
    raw["turns"] = dict(natural=[turn(seed, i) for i in range(3)], trunk0=[turn(reference, i) for i in range(2)])
    refs = _failed_references(folder, raw, [natural, trunk])
    assert refs["natural", 0]["command"] == "pytest -q" and refs["natural", 1]["command"] == "pytest"
    assert refs["natural", 0]["expected"] == seed["ops"][0]["expected"]
    assert refs["trunk0", 0]["expected"] == natural["ops"][0]["expected"]
    assert refs["trunk0", 1] == reference["ops"][1]  # in flight, no second response

    trunk["ops"] = [tool("2 passed in 2.25s\n")]
    with pytest.raises(ValueError):
        _failed_references(folder, raw, [natural, trunk])
    raw["turns"]["trunk0"].pop()
    assert len(_failed_references(folder, raw, [natural, trunk])) == 4  # retain the first mismatch
    raw["turns"]["natural"][0]["reuse"]["expected"] = "0" * 64
    with pytest.raises(ValueError, match="failed reuse origin"):
        _failed_references(folder, raw, [natural, trunk])


def test_deselected_clock_only_in_new_xarray_scope():
    from evaluation.workloads.common.replay.replay import compare_operation

    task = "xarrayclean"
    scope = derived.PYTEST_SCOPE
    g = dict(task=task, scope=scope, schedule=flash.DESIGNED, protocol=flash.PROTOCOL,
             limits=dict(feedback_policy=policy(schedule=flash.DESIGNED, task=task, scope=scope)))
    sample = tool("9 passed, 4 skipped, 15929 deselected in 2.77s\n")
    view = dict(sample["feedback"], stdout="9 passed, 4 skipped, 15929 deselected in 2.76s\n")
    first = shared.public_op(g, sample)
    assert first["replay_rules"] == ["stdout/test-duration"]
    assert compare_operation(g, first, view)[2] is None
    for change in (dict(exit_code=1), dict(stdout=view["stdout"].replace("15929", "15928")),
                   dict(stdout=view["stdout"].replace("passed", "failed")),
                   dict(stdout=view["stdout"] + "unexpected\n")):
        assert compare_operation(g, first, {**view, **change})[2]
    old = dict(g, scope="xarrayclean-bpo", limits=dict(feedback_policy=policy(schedule=flash.DESIGNED, task=task)))
    assert "replay_expected" not in shared.public_op(old, sample)
    assert compare_operation(old, first, view)[2]


def test_empty_pytest_summary_keeps_the_error_and_exact_capture(monkeypatch):
    from evaluation.workloads.common.replay.replay import compare_operation, freeze_comparison
    from evaluation.workloads.tasks.xarray import display

    scope = derived.PYTEST_SCOPE
    g = dict(task="xarrayclean", scope=scope, registration_digest=display.REGISTRATION,
             schedule=flash.DESIGNED, protocol=flash.PROTOCOL,
             limits=dict(feedback_policy=policy(schedule=flash.DESIGNED, task="xarrayclean", scope=scope)))
    op = tool("no tests ran in 0.45s\n")
    view = op["feedback"]
    view.update(exit_code=4, stderr="not found: suite\n")
    op["expected"] = identity(view)
    assert not freeze_comparison(g, "b0p2", op)[1]
    monkeypatch.setitem(display.PAIRS, identity(op["command"]), op["expected"])
    assert not freeze_comparison(dict(g, registration_digest="a"*64), "b0p2", op)[1]
    assert not freeze_comparison(g, "natural", op)[1]
    projection, rules = freeze_comparison(g, "b0p2", op)
    public = dict(shared.public_op(g, op), replay_expected=identity(projection), replay_rules=rules)
    changed = dict(view, stdout="no tests ran in 1.00s\n")
    assert compare_operation(g, public, changed)[2] is None
    for delta in (dict(stderr=""), dict(exit_code=0), dict(stdout="1 passed in 1.00s\n"),
                  dict(stdout_truncated=True), dict(stdout=changed["stdout"] * 2)):
        assert compare_operation(g, public, {**changed, **delta})[2]


def test_reviewed_compiler_messages_preserve_membership_and_boundaries(monkeypatch):
    from evaluation.workloads.common.replay.replay import compare_operation, freeze_comparison, maven_presentation
    from evaluation.workloads.tasks.maven import stabilize

    g = dict(task="maven", scope="maven-derived-bpo", registration_digest=stabilize.REGISTRATION,
             schedule=flash.DESIGNED, protocol=flash.PROTOCOL,
             presentation=maven_presentation(),
             limits=dict(feedback_policy=policy(schedule=flash.DESIGNED, task="maven")))
    a = "[WARNING] /src/Test.java:[2,2] [UnusedMethod] A\n"
    b = "[WARNING] /src/Test.java:[4,1] [UnusedMethod] B\n"
    c = "[WARNING] /src/Other.java:[1,3] [UnusedMethod] C\n"
    op = dict(tool(a + b + a + c), command="cat build.log")
    monkeypatch.setitem(stabilize.PAIRS, identity(op["command"]), op["expected"])
    assert not freeze_comparison(dict(g, registration_digest="b"*64), "b1p1", op)[1]
    projected, rules = freeze_comparison(g, "b1p1", op)
    public = dict(shared.public_op(g, op), replay_expected=identity(projected), replay_rules=rules)
    assert rules == [stabilize.RULE]
    assert compare_operation(g, public, dict(op["feedback"], stdout=b + a + a + c))[2] is None
    for other in (b + a + c, a + a + c + b, a + b + b + c, a + b + a + c.replace("WARNING", "ERROR")):
        assert compare_operation(g, public, dict(op["feedback"], stdout=other))[2]
