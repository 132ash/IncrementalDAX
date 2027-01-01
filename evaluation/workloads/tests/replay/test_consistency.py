"""Exercise registered rollout feedback and the generic first-divergence path."""
import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from evaluation.workloads.common.sampling import flash, rollout
from evaluation.workloads.runner.engine import LIMIT, PathRun
from evaluation.workloads.runner.events import identity
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.vm.guest_shell import Capture, c4_scripts
from evaluation.workloads.common.replay import replay
from evaluation.workloads.common.graphs.trie import fold
from evaluation.workloads.tests.fixtures import graph, operation, response


@pytest.mark.parametrize("task", ["c4", "maven", "pdf"])
def test_shared_replay_checks_task_feedback_without_wait(tmp_path, task):
    schedule = flash.SHARED_SCHEDULE
    limits = rollout.limits("rollout-tvcache", task=task, protocol=flash.PROTOCOL, schedule=schedule)
    g = dict(graph(task), strategy="rollout-tvcache", schedule=schedule, limits=limits, shell_policy=flash.SHELL_POLICY)
    data = dict(c4_frontier=dict(shards=True)) if task == "c4" else {}
    view = response("x" * (LIMIT + 1) if task == "maven" else "ok", **data)
    op = dict(operation(g, view), **data)

    async def create(work):
        assert bool(work.get("c4_frontier")) == (task == "c4")
        assert ("shell_limit" in work) == (task == "maven")
        return "sid"

    async def execute(sid, step):
        assert step["output_limit"] == (flash.MAVEN_CAPTURE if task == "maven" else LIMIT)
        assert bool(step.get("c4_frontier")) == (task == "c4")
        return view

    backend = SimpleNamespace(create=create, exec=execute, session=SimpleNamespace(target={"backend": "idax-full"}),
                              sandbox_ids={"sid": "root"}, root_io=lambda _: {})
    engine = SimpleNamespace(rows=[], now=lambda: 0, replay=True, backend=backend, graph=g, probe=None,
                             work={}, switches={}, out=tmp_path, checks=SimpleNamespace(visit=lambda *a, **kw: None))
    path = PathRun(engine, dict(id="n0", parent=None, ops=[]))
    asyncio.run(path.start())
    asyncio.run(path.operation(op))
    assert engine.rows[1].get("reader") == (replay.MAVEN_UNITS if task == "maven" else None)
    if task == "c4":
        assert replay.compare_operation(g, op, response("ok", c4_frontier=dict(shards=False)))[-1] == "c4_frontier"
        assert replay.compare_operation(g, op, view, reader=replay.MAVEN_UNITS)[-1] == "capture"


def test_shared_patr_barrier_waits_for_peer_without_scoring():
    a, b = dict(id="a", ops=[dict(kind="TOOL")]), dict(id="b", ops=[dict(kind="ARTIFACT")])
    graph = dict(task="c4", strategy="rollout-patr", schedule=flash.SHARED_SCHEDULE, waves=[dict(paths=[a, b])])
    rows = [dict(kind="TOOL", branch_id="a", start_ns=0, end_ns=8),
            dict(kind="ARTIFACT", branch_id="b", start_ns=8, end_ns=9)]
    verify_events(graph, dict(events=rows))
    rows[1]["start_ns"] = 7
    with pytest.raises(ValueError, match="PaTR"):
        verify_events(graph, dict(events=rows))


@pytest.mark.parametrize("a,b,rule", [
    ("Ran 2 tests in 0.032s", "Ran 2 tests in 9.921s", "test-duration"),
    ("=== 3 passed, 1 failed in 0.12s ===", "=== 3 passed, 1 failed in 1.42s ===", "test-duration"),
    ("real\t0m0.421s\nuser\t0m0.421s\nsys\t0m0.012s",
     "real\t1m0.000s\nuser\t0m0.001s\nsys\t0m0.969s", "shell-time"),
    ("-rw-r--r-- 1 u g 320 Dec 29 11:21 foo", "-rw-r--r-- 1 u g 320 Dec 29 11:22 foo", "listing-date"),
    ("self = <pkg.TestFoo object at 0xabcdef>", "self = <pkg.TestFoo object at 0x000111>", "pytest-instance"),
])
def test_template_and_rule_are_both_bound(a, b, rule):
    g, sample, other = graph(), response(a), response(b)
    op = operation(g, sample)
    assert op["replay_rules"] == ["stdout/" + rule]
    assert replay.compare_operation(g, op, other) == (identity(other), op["replay_expected"], None)
    assert op["expected"] != identity(other) and sample["stdout"] == a
    assert replay.compare_operation(g, op, response(b + "\nextra"))[-1]
    literal = response(replay.compare_feedback(g, sample)["stdout"])
    assert replay.compare_operation(g, op, literal)[-1] == "rules"
    for change in (dict(stderr="x"), dict(shell_state_id="b"*64), dict(signal=1),
                   dict(exit_code=1), dict(subshell=True), dict(timed_out=True)):
        assert replay.compare_operation(g, op, response(b, **change))[-1]


def test_distinct_outputs_do_not_become_one_prefix():
    g = graph()
    views = [response("Ran 1 test in 0.%ds" % i) for i in (3, 7)]
    tools = [operation(g, v) for v in views]
    assert tools[0]["replay_expected"] == tools[1]["replay_expected"]
    assert tools[0]["expected"] != tools[1]["expected"]
    for kind in ("SCORE", "ARTIFACT", "VERIFY"):
        assert replay.compare_operation(g, operation(g, views[0], kind=kind), views[1])[-1] == "feedback"
    terminal = [operation(g, response(), kind=k) for k in ("ARTIFACT", "VERIFY")]
    waves = fold([dict(id=str(n), ops=[op] + terminal) for n, op in enumerate(tools)])
    assert len(waves) == 1 and len(waves[0]["paths"]) == 2


@pytest.mark.parametrize("a,b", [
    ("error: 0.034s", "error: 0.009s"), ("Ran 3 tests in 0.1s", "Ran 4 tests in 0.2s"),
    ("2020-01-01T10:11:12Z", "2021-01-01T10:11:12Z"),
    ("file 0x123abcd", "file 0x123abce"), ("user\t0m0.350s", "user\t0m0.322s"),
    ("[INFO] Total time:  2.239 s", "[INFO] Total time:  0.100 s"),
])
def test_unrelated_numbers_stay_exact(a, b):
    g = graph()
    assert replay.compare_operation(g, operation(g, response(a)), response(b))[-1]


@pytest.mark.parametrize("task,line", [
    ("maven", "2026-12-03T03:04:05.010Z main DEBUG jdk.internal.loader.ClassLoaders$AppClassLoader@abcdef\n"),
    ("c4", "self = <class.TestFoo object at 0xabcdef>\n"),
])
def test_repeated_identity_preserves_aliases(task, line):
    g = graph(task)
    op = operation(g, response(line * 2))
    other = line.replace("abcdef", "123456")
    assert replay.compare_operation(g, op, response(other * 2))[-1] is None
    assert replay.compare_operation(g, op, response(line + other))[-1] == "feedback"


def test_complete_javac_groups_are_symmetric_and_local():
    g = graph("maven")
    a = "[WARNING] /src/X.java:[1,2] [UnusedVariable] first\n"
    b = a.replace("[1,2]", "[3,4]").replace("first", "second")
    op = operation(g, response("11:" + a + "12:" + b))
    assert op["replay_rules"] == ["stdout/compiler-order"]
    assert replay.compare_operation(g, op, response("11:" + b + "12:" + a))[-1] is None
    for changed in (b, a.replace("X.java", "Y.java"), a.replace("Variable", "Method"), a.rstrip()):
        assert replay.compare_operation(g, op, response("11:" + b + "12:" + changed))[-1]
    assert replay.compare_operation(g, op, response("10:" + a + "12:" + b))[-1]


@pytest.mark.parametrize("binary", [False, True])
def test_digest_covers_invisible_bytes(binary):
    def capture(byte):
        c = Capture(LIMIT, digest=True)
        parts = [b"abc", byte, b"\n"] if binary else [b"x" * LIMIT, byte, b"y" * LIMIT]
        for part in parts:
            c.append(part)
        fields = c.fields("stdout")
        assert fields["stdout_sha256"] == sha256(b"".join(parts)).hexdigest()
        return response(**fields)
    assert replay.policy()["capture_bytes"] == LIMIT
    a, b = capture(b"\xfe"), capture(b"\xff")
    assert a["stdout"] == b["stdout"] and a["stdout_bytes"] == b["stdout_bytes"]
    g = graph()
    op = operation(g, a)
    assert "replay_expected" not in op
    assert replay.compare_operation(g, op, b)[-1] == "feedback"
    del b["stdout_sha256"]
    assert replay.compare_operation(g, op, b)[-1] == "capture"


def test_first_reply_to_diverge_wins(tmp_path):
    g = graph()
    op = operation(g, response("private data"))
    for index in (2, 1):
        row = dict(index=index, event_id="e1", branch_id="t0")
        with pytest.raises(ValueError, match="first divergence") as exc:
            replay.verify_operation(tmp_path, g, op, response("private failure"), row)
        assert "private" not in str(exc.value)
    first = (tmp_path / "first-divergence.json").read_text()
    assert json.loads(first)["operation"] == 3 and "private" not in first


def test_runner_preserves_raw_evidence_and_stops_on_first_difference(tmp_path):
    g = dict(graph(), strategy="rollout-tvcache", shell_policy="bash-subshell-v1")
    op = operation(g, response("Ran 2 tests in 0.123s"))
    answers = iter(["Ran 2 tests in 1.123s", "Ran 3 tests in 1.123s"])

    async def execute(sid, step):
        assert step["command"] == "private" and step["guard"] and step["digest"]
        return response(next(answers))

    backend = SimpleNamespace(exec=execute, root_io=lambda _: {})
    engine = SimpleNamespace(rows=[], now=lambda: 0, replay=True, backend=backend, graph=g, probe=None,
                             out=tmp_path, checks=SimpleNamespace(visit=lambda *a, **kw: None))
    path = PathRun(engine, dict(id="n0", parent=None, ops=[]))
    path.sid, path.vm = "sid", "vm"
    asyncio.run(path.operation(op))
    assert engine.rows[0]["feedback_id"] == op["replay_expected"]
    assert engine.rows[0]["raw_feedback_id"] != op["expected"]
    with pytest.raises(ValueError, match="first divergence"):
        asyncio.run(path.operation(op))
    assert path.path["ops"] == [op]
    assert json.loads((tmp_path / "first-divergence.json").read_bytes())["operation"] == 2
    assert len((tmp_path / "feedback.jsonl").read_bytes().splitlines()) == 2


def test_c4_observes_real_scripts_only(tmp_path):
    src, dst = tmp_path / "compress.py", tmp_path / "decompress.py"
    src.touch()
    dst.symlink_to(src)
    assert c4_scripts(tmp_path) == 0
    src.write_text("#")
    assert c4_scripts(tmp_path) == 1
    dst.unlink()
    dst.write_text("#")
    assert c4_scripts(tmp_path) == 3
    src.unlink()
    assert c4_scripts(tmp_path) == 2
    for mask in range(4):
        for path in ("trunk0", "b0p1"):
            stop = rollout.boundary("rollout-bpo", path, [], 0, scope="c4-fork", c4_scripts=mask)
            assert stop == ("cut" if mask and path == "trunk0" else None)
    with pytest.raises(ValueError):
        rollout.boundary("rollout-bpo", "trunk0", [], 0, scope="c4-fork")


def test_unknown_protocol_and_rules_stay_closed():
    g = graph()
    with pytest.raises(ValueError):
        replay.comparison(dict(g, protocol="old"), response())
    g["limits"]["feedback_policy"]["other"] = "ignore"
    with pytest.raises(ValueError):
        replay.comparison(g, response())
    with pytest.raises(ValueError):
        replay.check_rules("c4", ["stdout/compiler-order"])
