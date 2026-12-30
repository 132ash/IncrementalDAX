"""Check adaptive schedules, receipts and exact offline compilation without a VM."""
import asyncio
import json

import pytest

from evaluation.workloads.common.sampling.agent_provider import AgentProviderError
from evaluation.workloads.inputs import rollout_workload, workload
from evaluation.workloads.common.graphs.portable import export, export_rollouts, portable
from evaluation.workloads.common.sampling.rollout import (
    Rollout,
    WIDTHS,
    hint,
    prompt,
    suggestions,
    action_key,
    logical_paths,
    old_inputs,
)
from evaluation.workloads.runner.engine import Engine as Runner, graph_id, validate
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.runner.metrics import quality, verify_events
from evaluation.workloads.runner.policy import AGENT_TASKS
from evaluation.workloads.runner.run import next_sample, read_graph, read_trajectory
from evaluation.workloads.common.graphs.suffix import leaves, single
from evaluation.workloads.common.replay.replay import replay_feedback
from evaluation.workloads.common.graphs.trie import fold
from evaluation.workloads.tests.fixtures import Engine, Path, Playback, Provider, reject, sample


@pytest.mark.parametrize("strategy,saves,forks,calls,scores", [
    ("bpo", 3, 9, 56, 0), ("tvcache", 1, 7, 106, 0), ("patr", 9, 12, 64, 16),
])
def test_all_pinned_contracts_freeze_and_match_their_own_events(strategy, saves, forks, calls, scores):
    for task in AGENT_TASKS:
        raw = sample(strategy, task=task)
        graph = portable(raw)
        summary = quality(graph)
        assert summary["task"] == task and graph["sample_digest"] == raw["digest"]
        assert (summary["saves"], summary["forks"], summary["calls"], summary["scores"]) == (
            saves, forks, calls, scores)
        runner = Playback(graph)
        asyncio.run(Runner.playback(runner))
        verify_events(graph, dict(events=runner.events))
        assert runner.closed == [([p["id"] for p in w["paths"] if p["save"]], w["release"]) for w in graph["waves"]]
        if strategy == "tvcache" and task == "maven":
            op = graph["waves"][0]["paths"][0]["ops"][0]
            assert op["expected"] != op["replay_expected"]
            runner.events[0]["feedback_id"] = op["expected"]
            with pytest.raises(ValueError, match="off-graph"):
                verify_events(graph, dict(events=runner.events))


@pytest.mark.parametrize("early", [False, True])
def test_patr_all_verdicts_follow_the_score_barrier(early):
    graph = portable(sample("patr", early=early))
    runner = Playback(graph)
    asyncio.run(Runner.playback(runner))
    verify_events(graph, dict(events=runner.events))
    assert all(ops[-1] == "SCORE" for ops in runner.at_barrier.values())
    assert sum(e["kind"] == "VERIFY" for e in runner.events) == (4 if early else 7)
    # Both corruptions preserve all per-path command sequences and digests.
    first = next(e for e in runner.events if e["kind"] == "ARTIFACT")
    first["start_ns"] -= 1
    with pytest.raises(ValueError, match="score barrier"):
        verify_events(graph, dict(events=runner.events))
    first["start_ns"] += 1
    exit_event = next(e for e in runner.events if e["kind"] == "RETIRE")
    exit_event["start_ns"] = first["start_ns"]
    with pytest.raises(ValueError, match="before verdicts"):
        verify_events(graph, dict(events=runner.events))


def test_only_the_current_contract_and_matching_offer_follow_tool_feedback():
    spec = dict(prompt="task", cwd="/app")
    hist = [dict(result="x" * 2400) for _ in range(6)]
    for offered in (None, dict(command="ls", role="inspect")):
        query = prompt(spec, hist, 4, 1, offered)
        history, boundary, decision = query.partition("\nEnd of history. ")
        assert boundary and history.count("x" * 2400) == len(hist)
        assert "Stage 4, 1 decisions left" in decision and "shell-v1" in decision
        assert "first line" in decision and "line 2" in decision
        assert ("adopt" in decision) == bool(offered)


def test_no_graph_on_unresolved_provider_failure_or_old_concurrency():
    class Unavailable(Provider):
        async def decide(self, prompt, rid):
            raise AgentProviderError("unresolved request")

    e = Engine("rollout-tvcache")
    with pytest.raises(AgentProviderError, match="unresolved request"):
        asyncio.run(Rollout(e.graph, Unavailable())(e))
    assert not e.graph["waves"] and not e.graph["endings"] and not e.graph["scores"]
    old = Provider()
    old.cfg = dict(old.cfg, http_concurrency=1)
    with pytest.raises(ValueError, match="client configuration"):
        Rollout(e.graph, old)
    frozen = portable(sample("bpo", early=True))
    frozen["provider"] = old.cfg
    reject(frozen)
    raw = sample("bpo", early=True)
    raw["endings"]["trunk0"] = "provider_error"
    reject(raw)


def test_prior_sessions_distinguish_manual_setup_and_unshared_tool_prefix():
    guided, gpt, smoke = old_inputs("maven", workload("maven"))
    assert guided["excluded"] == gpt["excluded"] == "guided"
    assert smoke["manual_setup"] == 3 and smoke["common_tools"] == 0 and smoke["failures"] > 0
    with pytest.raises(ValueError, match="changed prior"):
        old_inputs("maven", dict(workload("maven"), cwd="/"))


@pytest.mark.parametrize("invalid", [{"completion_tokens": 4097}, {"cache_hit_tokens": 15},
                                     {"cost_usd": 0}, {"prompt_sha256": "e" * 64}])
def test_unverified_decision_cannot_execute_even_one_command(invalid):
    class BadReceipt(Provider):
        async def decide(self, prompt, rid):
            answer, meta = await super().decide(prompt, rid)
            return answer, dict(meta, **invalid)

    graph = Engine("rollout-bpo").graph
    path = Path("trunk0", None)
    with pytest.raises(ValueError):
        asyncio.run(Rollout(graph, BadReceipt()).path(path, stop=1))
    assert not path.path["ops"] and not graph["turns"]["trunk0"]


def test_tvcache_replays_pilots_and_preserves_failed_operations():
    raw = sample("tvcache")
    g = portable(raw)
    assert [len(w["paths"]) for w in raw["waves"]] == [2, 6]
    assert [len(w["paths"]) for w in g["waves"]] == [2, 7]
    paths = logical_paths(g)
    assert fold(paths) == g["waves"]
    assert paths[0]["ops"][0]["status"] == 1
    assert all("feedback" not in o for p in paths for o in p["ops"])
    assert paths[0]["ops"][0] == paths[2]["ops"][0]
    assert not g["turns"]["t0"][0]["hint"] and g["turns"]["t2"][0]["adopt"]
    assert g["turns"]["t7"][0]["hint"] and not g["turns"]["t7"][0]["adopt"]
    raw["turns"]["t2"][1]["inference"]["prompt_sha256"] = "e"*64
    reject(raw)
    g["turns"]["t7"][1]["hint"] = "3"*64
    reject(g)


def test_eight_immediate_submissions_leave_one_vm_and_no_artificial_tool_or_checkpoint():
    class Submit(Provider):
        async def decide(self, prompt, rid):
            _, meta = await super().decide(prompt, rid)
            answer = {"submit": True}
            return answer, dict(meta, response_sha256=identity(answer))

    raw = sample("tvcache", provider=Submit())
    graph = portable(raw)
    summary = quality(graph)
    assert summary["calls"] == summary["saves"] == summary["forks"] == 0
    assert len(raw["endings"]) == len(logical_paths(graph)) == 8
    assert summary["frontier"] == "1" and not leaves(graph)
    runner = Playback(graph)
    asyncio.run(Runner.playback(runner))
    assert [e["kind"] for e in runner.events] == ["ARTIFACT", "VERIFY", "RETIRE"]
    verify_events(graph, dict(events=runner.events))


def test_hint_requires_the_exact_prior_action_and_feedback():
    p = {"id": "t0", "ops": [dict(command=cmd, stdin="", expected="a"*64, kind="TOOL",
                                    status=0, timeout=900) for cmd in ("ls", "pwd", "make")]}
    turns = {"t0": [dict(role=role) for role in ("inspect", "inspect", "attempt")]}
    catalog = suggestions([p], turns)
    op = action_key(p["ops"][0])
    assert hint(catalog, [op])["command"] == "pwd"
    for key, value in (("expected", "b"*64), ("status", 1), ("command", "ls -A"), ("timeout", 1)):
        assert not hint(catalog, [dict(op, **{key: value})])
    assert not hint(catalog, p["ops"][:2])


@pytest.mark.parametrize("embedded", [
    "python3 -c 'print(123)'", "echo answer | bash", "ls && cat <<EOF\nanswer\nEOF",
    "pwd; git apply change", "tar xf archive # the rest of my answer",
])
def test_hint_stops_at_code_even_when_marked_as_preparation(embedded):
    commands = ("pwd; git status --short\nls -A | sed -n '1,12p'", embedded, "ls")
    ops = [dict(command=cmd, stdin="", expected="a"*64, kind="TOOL", status=0, timeout=900)
           for cmd in commands]
    catalog = suggestions([dict(id="t0", ops=ops)], {"t0": [dict(role="prepare")] * 3})
    assert hint(catalog, [])["command"] == commands[0]
    assert len(catalog) == 1


def test_patr_ties_are_stable_and_every_survivor_has_a_real_checkpoint():
    g = portable(sample("patr"))
    assert [p["decision"] for p in g["waves"][0]["paths"]] == ["expand", "continue", "continue", "prune"]
    assert sum(bool(p["save"]) for w in g["waves"] for p in w["paths"]) == 9
    assert sum(p["decision"] == "prune" for w in g["waves"] for p in w["paths"]) == 3
    g["progress"]["g0p2"]["score"] += 1
    reject(g)


def test_mixed_patr_submission_cannot_be_resumed_or_padded():
    class Partial(Provider):
        async def decide(self, prompt, rid):
            self.early = rid.startswith(("g0p1-", "g0p2-", "g0p3-", "g1"))
            return await super().decide(prompt, rid)

    g = portable(sample("patr", provider=Partial()))
    assert [len(w["paths"]) for w in g["waves"]] == [4, 2]
    assert [p["parent"] for p in g["waves"][1]["paths"]] == ["g0p0"] * 2
    assert g["waves"][1]["release"] == ["g0p0"] and len(g["scores"]) == 5
    assert set(g["endings"].values()) == {"submitted"}
    g["scores"]["g1p0"]["passed"] = True
    reject(g)


def test_bpo_direct_attempt_skips_the_cut_even_if_the_next_action_inspects():
    class Direct(Provider):
        async def decide(self, prompt, rid):
            answer, meta = await super().decide(prompt, rid)
            if rid == "trunk0-3":
                answer["role"] = "attempt"
                meta["response_sha256"] = identity(answer)
            return answer, meta

    g = portable(sample("bpo", provider=Direct()))
    assert [len(w["paths"]) for w in g["waves"]] == [1, 1, 1, 4]
    assert len(g["turns"]["trunk0"]) == 7 and len(g["scores"]) == 5
    g["waves"][-1]["paths"][0]["decision"] = "prune"
    reject(g)


@pytest.mark.parametrize("strategy", ["bpo", "patr", "tvcache"])
def test_early_stops_and_single_suffix(strategy):
    short = portable(sample(strategy, early=True))
    assert set(short["endings"].values()) == {"submitted"}
    if strategy != "tvcache":
        assert not leaves(short) and len(short["waves"]) == 1
    full = portable(sample(strategy))
    if strategy == "bpo":
        assert [len(w["paths"]) for w in full["waves"]] == [1, 1, 1, 1, 6]
    leaf = leaves(full)[0]
    graph = single(full, leaf)
    assert validate(graph) and all(len(w["paths"]) == 1 for w in graph["waves"])
    runner = Playback(graph)
    asyncio.run(Runner.playback(runner))
    verify_events(graph, dict(events=runner.events))
    graph["waves"][-1]["paths"][0]["ops"][-2]["command"] = "true"
    reject(graph)


def test_maven_clock_fields_cannot_merge_feedback_or_erase_errors():
    def view(n):
        return dict(stdout=f"[INFO] Total time:  {n}.321 s\n[ERROR] failure\n", stderr="",
                    stdout_truncated=False, stderr_truncated=False)
    assert identity(view(2)) != identity(view(3))
    before = replay_feedback("maven", view(2))
    assert before == replay_feedback("maven", view(3)) and "[ERROR] failure" in before["stdout"]
    assert before != replay_feedback("maven", dict(view(2), stderr="error"))
    assert replay_feedback("c4", view(2)) == view(2)


def test_fork_replay_ignores_only_complete_clock_fields_in_identified_lines():
    def view(minute):
        return dict(stdout=f"-rw-r--r-- 1 root root 42 Dec 29 12:{minute} smoke.sh\n",
                    stderr=f"2026-12-29T12:{minute}:00.123Z main ERROR lookup failed\n",
                    stdout_truncated=False, stderr_truncated=False, exit_code=1, shell_state_id="b"*64)

    def compare(result):
        return replay_feedback("maven", result, scope="maven-fork")

    a, b = view(20), view(21)
    assert replay_feedback("maven", a) != replay_feedback("maven", b)
    assert compare(a) == compare(b) and a == view(20)
    assert compare(dict(a, stdout_truncated=True)) != compare(dict(b, stdout_truncated=True))
    for changed in [dict(exit_code=0), dict(shell_state_id="c"*64), dict(stderr=b["stderr"] + "12:21"),
                    dict(stdout=b["stdout"].replace("42", "43")), dict(stderr=b["stderr"].replace("failed", "ok"))]:
        assert compare(a) != compare(dict(b, **changed))


def test_log4j_clock_profile_preserves_diagnostics_and_source():
    from evaluation.workloads.common.replay.replay import LOG4J_CLOCKS
    stamp = "2026-12-29T12:00:00.123Z"
    text = (f"13:{stamp} main ERROR abc\n{stamp} pool-1-thread-1 TRACE Stopping\n"
            f"{stamp} main DEBUG Took 0.012345 seconds to load 12 plugins from "
            "jdk.internal.loader.ClassLoaders$AppClassLoader@a1b2c3\n")

    def compare(value, *, profile=LOG4J_CLOCKS, truncated=False, scope="maven-fork"):
        result = dict(stdout=value, stdout_truncated=truncated, stderr="", stderr_truncated=False)
        return replay_feedback("maven", result, scope=scope, profile=profile)

    changed = text.replace(stamp, "2026-12-30T12:00:00.581Z").replace("0.012345", "1.234567")
    assert compare(text, profile=None) != compare(changed, profile=None)
    assert compare(text) == compare(changed)
    assert compare(text, truncated=True) != compare(changed, truncated=True)
    for part in ("13:", "ERROR", "abc", "pool-1", "12 plugins", "a1b2c3"):
        assert compare(text) != compare(changed.replace(part, "X"))
    with pytest.raises(ValueError, match="unknown clock"):
        compare(text, scope="maven")


def test_diagnostics_only_reorders_complete_warnings_in_the_same_group():
    from evaluation.workloads.common.replay.replay import LOG4J_CLOCKS, MAVEN_DIAGNOSTICS, UNUSED_VARIABLES

    def warning(line, msg):
        return f"[WARNING] /src/A.java:[{line},3] [UnusedVariable] {msg}\n"

    a, b = warning(200, "one"), warning(100, "two")
    left = "5:" + a + "8:" + b + "[ERROR] invalid\n"
    right = "5:" + b + "8:" + a + "[ERROR] invalid\n"

    def compare(s, *, profile=MAVEN_DIAGNOSTICS, start=0, truncated=True):
        text = ("x" * start + "\n" + s).ljust(24576) if truncated else s
        return replay_feedback("maven", dict(stdout=text, stderr="", stdout_bytes=50000,
                                             stdout_truncated=truncated, stderr_truncated=False),
                               scope="maven-fork", profile=profile)

    assert compare(left) == compare(right)
    assert compare(left, truncated=False) == compare(right, truncated=False)
    assert compare(left, profile=LOG4J_CLOCKS) != compare(right, profile=LOG4J_CLOCKS)
    methods = [side.replace("UnusedVariable", "UnusedMethod") for side in (left, right)]
    assert compare(methods[0]) == compare(methods[1])
    assert compare(methods[0], profile=UNUSED_VARIABLES) != compare(methods[1], profile=UNUSED_VARIABLES)
    mixed = [side.replace("UnusedVariable", "UnusedMethod", 1) for side in (left, right)]
    assert compare(mixed[0]) != compare(mixed[1])
    assert compare(left, start=12200) != compare(right, start=12200)
    for field in ("5:", "100,3", "one", "[ERROR]", "A.java", "UnusedVariable"):
        assert compare(left) != compare(right.replace(field, "X", 1))
    for replace in (lambda s: s.replace("8:", "unrelated\n8:"),
                    lambda s: s.replace("[WARNING]", "[ERROR]"),
                    lambda s: s.replace("A.java", "B.java", 1)):
        assert compare(replace(left)) != compare(replace(right))


def test_fork_cut_is_on_the_build_command_only_on_the_trunk():
    from evaluation.workloads.common.sampling.rollout import boundary

    def cut(command, name="trunk0"):
        return boundary("rollout-bpo", name, [], 0, scope="maven-fork", command=command)

    for command in ("mvn --version", "ls /opt/maven", "grep compile pom.xml", "echo mvn compile",
                    "mvn -o -DskipTests help:effective-pom"):
        assert cut(command) is None
    for command in ("mvn -o compile", "cd src && ./mvnw -o \\\n -pl api,core -am package >build.log",
                    'export JAVA_HOME=/opt/jdk\n"$JAVA_HOME/bin/javac" @sources'):
        assert cut(command) == "cut"
        assert cut(command, "b0p0") is None


def codex_trace(task, strategy, *, immediate=False, mixed=False):
    """Exercise the actual CLI prompt and metadata checks without launching a model."""
    from evaluation.archive.workloads import codex_provider

    class Stub:
        cfg = codex_provider.provider_config()
        cost = None
        tokens = 0

        async def decide(self, query, rid):
            answer = dict(submit=True) if immediate else dict(role="inspect", command="ls")
            if mixed and rid == "t1-1":
                answer["role"] = "prepare"
            if mixed and rid == "t2-1":
                answer = dict(adopt=True)
            self.tokens += 15
            return answer, dict(prompt_tokens=10, completion_tokens=5, cache_hit_tokens=2, observed_wait_ns=1,
                                model_observed=None, events=["thread.started", "turn.started", "item.completed",
                                                             "turn.completed"],
                                attempt_digest=identity([task, strategy, rid]), request_id=rid,
                                response_sha256=identity(answer), prompt_sha256=identity(query),
                                provider_request_sha256=identity([task, strategy, rid, query]))

    engine = Engine(strategy, task)
    raw = engine.graph
    raw["origin"] = "codex-cli"
    asyncio.run(Rollout(raw, Stub())(engine))
    raw["digest"] = graph_id(raw)
    return raw


def test_codex_prefix_uses_effective_action_and_excludes_hint_metadata():
    raw = codex_trace("maven", "rollout-tvcache", mixed=True)
    pilots = raw["waves"][0]["paths"]
    assert pilots[0]["ops"][1]["role"] == "inspect" and pilots[1]["ops"][1]["role"] == "prepare"
    assert raw["turns"]["t2"][0]["adopt"]
    graph = portable(raw)
    first, second = graph["waves"][0]["paths"]
    assert first["traces"] == ["t0", "t2", "t3", "t4", "t5", "t6", "t7"]
    assert second["traces"] == ["t1"]
    assert "replay_expected" not in first["ops"][0]
    second["ops"][0]["role"] = "attempt"
    reject(graph)


@pytest.mark.parametrize("strategy", WIDTHS)
def test_codex_raw_sessions_are_neither_replayable_nor_individually_exportable(tmp_path, strategy):
    raw = codex_trace("xarray", strategy)
    file = tmp_path / "trajectory.json"
    file.write_bytes(canonical(raw) + b"\n")
    assert read_trajectory(file) == raw
    with pytest.raises(ValueError, match="not a replay graph"):
        read_graph(file)
    with pytest.raises(ValueError, match="complete batch"):
        export(file, tmp_path / "frozen")
    with pytest.raises(ValueError, match="upstream trajectory"):
        asyncio.run(Runner.playback(Playback(raw)))
    assert not (tmp_path / "frozen").exists()
    frozen = portable(raw)
    assert "record_type" not in frozen and frozen["sample_digest"] == raw["digest"]
    assert all(o["kind"] != "WAIT" and "feedback" not in o for p in logical_paths(frozen) for o in p["ops"])
    if strategy == "rollout-tvcache":
        assert len(logical_paths(frozen)) == 8 and quality(frozen)["frontier"] == "1"
    else:
        assert single(frozen, leaves(frozen)[0])["origin"] == "codex-cli"
    runner = Playback(frozen)
    asyncio.run(Runner.playback(runner))
    verify_events(frozen, dict(events=runner.events))
    next(iter(raw["turns"].values()))[0]["inference"]["prompt_sha256"] = "a" * 64
    reject(raw)
    frozen["prompt"] = "unexpected text"
    reject(frozen)


def test_codex_export_checks_last_digest_before_compiling_first_trajectory(tmp_path, monkeypatch):
    from evaluation.workloads.common.graphs.rollout_inventory import register, registration

    monkeypatch.setattr("evaluation.workloads.isolation.require_offline", lambda: None)
    register(tmp_path, codex=True)
    next_sample(tmp_path, "maven-rollout-tvcache", codex=True)
    with pytest.raises(ValueError, match="out of order"):
        next_sample(tmp_path, "maven-rollout-bpo", codex=True)
    verified = {}
    for row in registration(codex=True):
        trace = codex_trace(row["task"], row["strategy"], immediate=True)
        label = row["graph"]
        source = tmp_path / "upstream/sample" / label
        source.mkdir(parents=True)
        (source / "trajectory.json").write_bytes(canonical(trace) + b"\n")
        verified[label] = trace["digest"]
    with pytest.raises(ValueError, match="changed after audit"):
        export_rollouts(tmp_path, {**verified, label: "0" * 64})
    assert not (tmp_path / "frozen").exists()
    export_rollouts(tmp_path, verified)
    for label in verified:
        frozen = read_graph(tmp_path / "frozen" / (label + ".json"))
        assert frozen["sample_digest"] == verified[label] and quality(frozen)["calls"] == 0


@pytest.mark.parametrize("source", [{}, {"scope": "maven-fork"}, {"protocol": "native-rollout-v2"}])
def test_offline_resolver_applies_to_registered_graphs_and_legacy_fork(source):
    from types import SimpleNamespace
    from evaluation.workloads.runner.engine import PathRun

    started = []
    async def create(work):
        started.append(work)
        raise RuntimeError("stop before VM startup")

    work = dict(env={"LANG": "C"})
    runner = SimpleNamespace(work=work, graph=source, probe=None, rows=[], now=lambda: 0,
                             backend=SimpleNamespace(create=create))
    with pytest.raises(RuntimeError, match="before VM"):
        asyncio.run(PathRun(runner, dict(id="root", parent=None)).start())
    assert work == dict(env={"LANG": "C"})
    assert started[0]["env"].get("RES_OPTIONS") == runner.rows[0].get("resolver_options") == (
        "attempts:0" if source else None)


@pytest.mark.parametrize("scope", ["maven-fork", "c4-fork"])
def test_engineering_replay_guest_and_archived_receipts(scope):
    from evaluation.workloads.runner.main_report import _guest_size
    name = scope.removesuffix("-fork")
    graph = dict(scope=scope, input=rollout_workload(name))
    smaller = dict(replay_guest_mib=4096, replay_vcpus=1)
    assert _guest_size(dict(graph, input=workload(name)), {}) == (2, 8192)
    assert _guest_size(graph, smaller) == (1, 4096)
    assert _guest_size({}, smaller) == (1, 4096)
    with pytest.raises(ValueError, match="explicit 1x4096"):
        _guest_size(graph, {})
    with pytest.raises(ValueError, match="1x4096"):
        _guest_size(graph, dict(replay_guest_mib=8192, replay_vcpus=2))


def test_interrupted_tool_is_private_and_has_no_fabricated_feedback(tmp_path):
    from types import SimpleNamespace
    from evaluation.workloads.runner.engine import PathRun
    from evaluation.workloads.runner.vm.guest_shell import initial_diagnostics
    from evaluation.workloads.runner.vm.transport import ShellExited

    diagnostic = dict(initial_diagnostics(), stage="executing", command_started=True,
                      channel="control", fault="eof", shell_exit_code=1)
    calls = []
    async def lost(sid, step):
        calls.append(step["command"])
        raise ShellExited("shell_exited:control:eof:exit_code=1", diagnostic)

    path = dict(id="t1", parent=None, ops=[])
    runner = SimpleNamespace(backend=SimpleNamespace(root_io=lambda sid: {}, exec=lost), out=tmp_path,
                             current=dict(paths=[path], release=[]), replay=False, probe=None, rows=[],
                             graph=dict(strategy="rollout-tvcache", waves=[]), now=lambda: 1)
    branch = PathRun(runner, path)
    branch.sid = "vm"
    with pytest.raises(ShellExited):
        asyncio.run(branch.exec("private-command"))
    assert calls == ["private-command"] and not path["ops"] and not (tmp_path / "feedback.jsonl").exists()
    summary = Runner.failure_diagnostics(runner)
    assert b"private-command" not in canonical(summary)
    event, = json.loads((tmp_path / "failed-events.json").read_bytes())
    assert "exit_code" not in event and "feedback_id" not in event
    partial = json.loads((tmp_path / "partial.json").read_bytes())
    item = partial["unfinished_wave"]["paths"][0]["interrupted"]
    assert item == dict(event="e0", kind="TOOL", command="private-command", timeout=900, stdin="",
                        shell_diagnostics=diagnostic)
    assert event["interrupted_sha256"] == identity(item)


@pytest.mark.parametrize("codex", [False, True], ids=["epcc", "codex"])
def test_dispatched_command_without_feedback_stops_retry(tmp_path, codex):
    from evaluation.workloads.common.graphs.rollout_inventory import register

    register(tmp_path, codex=codex, flash=not codex)
    label = "maven-rollout-tvcache" if codex else "maven-rollout-bpo"
    prior = tmp_path / "upstream/failed" / (label + "-1")
    prior.mkdir(parents=True)
    ledger = tmp_path / "upstream/costs" / (label + ".jsonl")
    ledger.parent.mkdir()
    ledger.write_bytes(canonical(dict(event="start" if codex else "catalog")) + b"\n")
    failed = dict(status="FAIL", variant="A", rollout_started=True,
                  service_cleanup=dict(verified=True, credentials_removed=True))
    (prior / "result.json").write_bytes(canonical(failed))
    events = prior / "failed-events.json"
    events.write_bytes(canonical([dict(kind="START"), dict(kind="TOOL")]))
    with pytest.raises(ValueError, match="dispatched operation"):
        next_sample(tmp_path, label, codex=codex)
    events.write_bytes(canonical([dict(kind="START")]))
    next_sample(tmp_path, label, codex=codex)
    if not codex:
        journal = prior / "dispatch.jsonl"
        journal.write_bytes(b'{"event":"e1"}\n')
        with pytest.raises(ValueError, match="dispatched operation"):
            next_sample(tmp_path, label)
        journal.unlink()
    (prior / "feedback.jsonl").write_text("{}\n")
    with pytest.raises(ValueError, match="cannot rerun"):
        next_sample(tmp_path, label, codex=codex)
