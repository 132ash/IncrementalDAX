"""The shared schedule compares completed work against the inherited frontier."""
from evaluation.workloads.common.sampling.shared_frontier import pause, select, winner


def tool(command, status=0, role="attempt"):
    return dict(kind="TOOL", command=command, role=role, status=status,
                expected="a" * 64, timeout=900, stdin="")


def test_one_or_two_saves_supply_four_real_bpo_siblings():
    from evaluation.workloads.common.sampling.rollout import bpo_children, flash
    def children(saved):
        return bpo_children(flash.SHARED_SCHEDULE, saved)
    assert not children([])
    assert children(["a"]) == [(f"b0p{i}", "a") for i in range(4)]
    assert children(["a", "b"]) == [("b0p0", "a"), ("b0p1", "a"), ("b1p0", "b"), ("b1p1", "b")]


def test_maven_pauses_on_build_then_new_progress_without_repeating_ancestor():
    setup = tool("export JAVA_HOME=/jdk", role="prepare")
    failed, compiled = tool("mvn -o compile", 1), tool("mvn -o package")
    runtime = tool("bash smoke.sh DEBUG")
    assert not pause("maven", "trunk0", [setup], [])
    assert pause("maven", "trunk0", [setup, failed], []) == "build"
    candidates = [dict(parent="trunk0", reason="build")]
    assert not pause("maven", "trunk1", [setup, failed, failed], candidates)
    assert pause("maven", "trunk1", [failed, compiled], candidates) == "build-ok"
    candidates.append(dict(parent="trunk1", reason="build-ok"))
    assert not pause("maven", "trunk2", [failed, compiled, runtime], candidates)
    assert select(candidates, dict(ops=[dict(kind="WAIT")])) == ["trunk0"]
    assert select(candidates, dict(ops=[runtime])) == ["trunk0", "trunk1"]

    assert pause("maven", "g0p0", [compiled], []) == "build-ok"
    assert not pause("maven", "g1p0", [compiled, compiled], [])
    assert pause("maven", "g1p0", [compiled, runtime], []) == "runtime"
    assert not pause("maven", "g2p0", [compiled, runtime, runtime], [])
    paths = [dict(id=f"g1p{i}", ops=[o]) for i, o in enumerate([failed, compiled, runtime])]
    assert winner("maven", paths, {"g1p2": "submitted"}, [setup]) == dict(parent="g1p1", reason="build-ok")


def test_other_tasks_use_real_attempts_and_a_single_stable_winner():
    attempted, failed = tool("run"), tool("fix", 1)
    assert not pause("sqlite", "trunk0", [tool("ls", role="inspect")], [])
    cuts = []
    for i in range(2):
        assert pause("sqlite", f"trunk{i}", [attempted] * (i + 1), cuts) == "attempt"
        cuts.append(dict(parent=f"trunk{i}", reason="attempt"))
    assert not pause("sqlite", "trunk2", [attempted] * 3, cuts)
    assert not pause("sqlite", "b0p1", [attempted], [])
    for gen in range(3):
        assert pause("sqlite", f"g{gen}p0", [attempted] * (gen + 1), []) == "attempt"
    assert not pause("sqlite", "g3p0", [attempted] * 4, [])
    paths = [dict(id=f"g0p{i}", ops=[op]) for i, op in enumerate([failed, attempted, attempted, attempted])]
    assert winner("sqlite", paths[::-1], {"g0p1": "submitted", "g0p3": "prune"}) == dict(
        parent="g0p2", reason="attempt")
    assert winner("sqlite", paths, {p["id"]: "submitted" for p in paths}) is None


def test_failed_c4_reuse_tracks_unanswered_tool_without_wait_or_duplicate_charge(tmp_path, monkeypatch):
    import pytest

    from evaluation.workloads.common.contracts import task_spec
    from evaluation.workloads.common.graphs import sampling
    from evaluation.workloads.common.sampling import flash, shared
    from evaluation.workloads.common.sampling.rollout import provider_config
    from evaluation.workloads.inputs import rollout_workload
    from evaluation.workloads.runner.engine import observable
    from evaluation.workloads.runner.events import canonical, identity
    from evaluation.workloads.tasks.c4.frontier import empty_evidence

    expected = sampling.registration(pilot="c4", batch_id="b" * 32)
    entry = expected[1]
    spec = task_spec("c4")
    common = dict(task="c4", schedule=flash.SHARED_SCHEDULE, registration_digest=identity(expected),
                  input=rollout_workload("c4"), provider=provider_config(native=True))
    actual = dict(stdout="/app\n", stderr="", exit_code=0, signal=None, shell_state_id="a" * 64,
                  timed_out=False, stdout_truncated=False, stderr_truncated=False, c4_frontier=empty_evidence())
    view = observable(actual, verbatim=True)
    op = dict(kind="TOOL", role="inspect", command="pwd", timeout=900, stdin="", feedback=view,
              expected=identity(view), c4_frontier=actual["c4_frontier"])
    parent = dict(id="trunk0", parent=None, ops=[op, dict(tool("ls"), role="inspect"),
                  dict(kind="ARTIFACT", expected="b"*64), dict(kind="VERIFY", expected="c"*64)])
    source = dict(**common, strategy=shared.BPO, digest="d"*64, waves=[dict(paths=[parent])],
                  turns={"trunk0": [{}, {}, {}]}, endings={"trunk0": "submitted"})
    monkeypatch.setattr(shared, "previous", lambda *a: {shared.BPO: source})
    donor, = shared.candidates(source)
    turns = [dict(role="inspect", stage=1, hint=None, adopt=False, reuse=shared.reference(donor, i))
             for i in range(2)]
    raw = dict(**common, origin=flash.ORIGIN, strategy=shared.PATR, capacity=4, waves=[], winners=[],
               protocol=flash.PROTOCOL, native=True, shell_policy=flash.SHELL_POLICY, limits=entry["limits"],
               contract=identity(spec), donors={shared.BPO: source["digest"]}, turns={"g0p0": turns}, scores={})
    sent = [dict(event=str(i), branch="g0p0", kind="TOOL", command=cmd, timeout=900, stdin="")
            for i, cmd in enumerate(("pwd", "ls"))]
    interrupted = {k: v for k, v in sent[1].items() if k != "branch"}
    interrupted["shell_diagnostics"] = None
    paths = [dict(id=f"g0p{i}", parent=None, ops=[], save=None) for i in range(4)]
    paths[0].update(ops=[op], interrupted=interrupted)
    events = [dict(event_id="start", branch_id="g0p0", kind="START", end_ns=1, resolver_options="attempts:0"),
              dict(event_id="0", branch_id="g0p0", kind="TOOL", index=0, before={}, exit_code=0,
                   end_ns=2, feedback_id=op["expected"]),
              dict(event_id="1", branch_id="g0p0", kind="TOOL", index=1, before={},
                   interrupted_sha256=identity(interrupted))]
    (tmp_path / "failed-events.json").write_bytes(canonical(events))
    (tmp_path / "dispatch.jsonl").write_bytes(b"".join(canonical(d) + b"\n" for d in sent))

    def audit():
        (tmp_path / "partial.json").write_bytes(canonical(dict(graph=raw, unfinished_wave=dict(paths=paths))))
        feedback = [dict(actual=actual, branch="g0p0", event="0", command="pwd", expected=None)]
        ledger = [dict(event="catalog", configuration=raw["provider"])]
        return sampling._failed_trace(tmp_path, entry["graph"], spec, feedback, ledger, expected)

    row, details = audit()
    assert row["decisions"] == row["reused"] == 2 and not row["unapplied_decisions"]
    assert row["dispatched_tools"] == 2 and row["completed_tools"] == row["missing_tool_feedback"] == 1
    assert details[0]["reused"] == 2
    turns[1]["reuse"]["source"] = "other"
    with pytest.raises(ValueError, match="failed reuse origin"):
        audit()
