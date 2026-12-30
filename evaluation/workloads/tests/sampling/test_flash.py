"""Exercise the real request builder, trace scheduler and offline reader with a local transport."""
import asyncio
import json

import pytest
import requests

from evaluation.workloads.common.sampling import agent_provider as epcc, flash
from evaluation.workloads.common.graphs.portable import portable
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.common.sampling.rollout import Rollout
from evaluation.workloads.runner.engine import Engine as Runner, graph_id, validate
from evaluation.workloads.runner.events import identity
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.tests.epcc_fixtures import (
    catalog, mock_epcc, native_reply, reply, response, scripted_http,
)
from evaluation.workloads.tests.fixtures import Engine, Playback


def client(tmp_path, label):
    return flash.client(tmp_path / (label + ".jsonl"), label, RequestQueue(tmp_path / "queue"), key="fixture-secret")


def test_native_probe_and_full_history_are_pinned_to_one_function(tmp_path, monkeypatch):
    history = [dict(role="inspect", command="pwd", result="exit_code=0\n/repo")]
    query = flash.prompt(dict(prompt="task", cwd="/repo"), history, 1, None, None, scope="maven-fork")
    body = flash.payload(query, native=True)
    assert body["messages"] == [dict(role="system", content=flash.NATIVE_SYSTEM), dict(role="user", content=query)]
    assert body["tools"][0]["function"]["parameters"] == flash.action_format()["json_schema"]["schema"]
    cfg = flash.config(native=True)
    assert cfg["format_sha256"] == identity(dict(tools=body["tools"], tool_choice="auto"))
    assert cfg["probe_sha256"] == identity(flash.NATIVE_PROBE) and cfg["system_sha256"] == identity(flash.NATIVE_SYSTEM)
    assert cfg["response_format"] == "tool_calls" and cfg["history_format"] == "native-query-v1"
    assert cfg["decision_format"] == flash.FORMAT and "response_format" not in body
    mock_epcc(monkeypatch, lambda data: ("submit", None) if data["history"] == history else pytest.fail(), native=True)
    probe = flash.client(tmp_path / "flash/probe.jsonl", "probe", RequestQueue(tmp_path / "window"),
                         key="fixture-secret", native=True)
    asyncio.run(probe.decide(flash.NATIVE_PROBE, "probe"))
    flash.verify_probe(tmp_path, native=True)
    with pytest.raises(ValueError, match="wrong Flash probe"):
        flash.verify_probe(tmp_path)
    sampler = flash.client(tmp_path / "fork.jsonl", "maven-rollout-bpo", RequestQueue(tmp_path / "window"),
                           key="fixture-secret", scope="maven-fork", native=True)
    answer, meta = asyncio.run(sampler.decide(query, "trunk0-2"))
    assert answer == {"submit": True}
    flash.check_receipt(meta, answer, "trunk0-2", set(), query, native=True)
    with pytest.raises(ValueError, match="changed Flash prompt"):
        flash.check_receipt(meta, answer, "trunk0-2", set(), query)


def test_current_prompt_keeps_history_and_only_the_visible_suggestion():
    spec = dict(prompt="task", cwd="/repo")
    history = [dict(role="prepare", command="mkdir data", result="exit_code=0"),
               dict(progress=dict(score=1))]
    hint = dict(role="inspect", command="ls -1", origins=["other branch"])
    args = (spec, history, 2, None, hint)
    previous = flash.prompt(*args, scope="maven-fork", shell_policy=flash.SHELL_POLICY)
    assert json.loads(previous)["feedback_rules"].endswith(flash.FORK_NOTE)
    queries = [flash.prompt(*args, scope=scope, protocol=flash.PROTOCOL, shell_policy=flash.SHELL_POLICY)
               for scope in (None, "c4-fork", "maven-fork")]
    assert len(set(queries)) == 1
    query = queries[0]
    task = json.loads(query)
    assert task["history"] == history and task["feedback_rules"].endswith(flash.STABLE_NOTE)
    assert task["optional_next_command"] == {"command": "ls -1", "purpose": "inspect"}
    assert "other branch" not in query and flash.FORK_NOTE not in query
    data = native_reply(1, "adopt")
    assert flash.parse(data, query, native=True)[0] == {"adopt": True}
    with pytest.raises(flash.InvalidDecision):
        flash.parse(data, "{}", native=True)


@pytest.mark.parametrize("change", ["multiple", "id", "name", "text", "empty", "extra", "trailing", "no_call"])
def test_native_malformed_call_never_supplies_a_command(tmp_path, monkeypatch, change):
    bad = native_reply(1, "attempt", "echo private")
    choice = bad["choices"][0]
    message = choice["message"]
    call, = message["tool_calls"]
    function = call["function"]
    if change == "multiple":
        message["tool_calls"].append(call)
    elif change == "id":
        call["id"] = " "
    elif change == "name":
        function["name"] = "another"
    elif change == "text":
        message["content"] = "echo private"
    elif change == "empty":
        function["arguments"] = ""
    elif change == "extra":
        function["arguments"] = '{"action":"submit","command":null,"private":1}'
    elif change == "trailing":
        function["arguments"] += "{}"
    else:
        bad = reply(1, "attempt", "echo private")
    good = native_reply(2, "inspect", "pwd")
    good["choices"][0]["message"]["content"] = ""
    sent = scripted_http(monkeypatch, [response(data=bad), response(data=good)])
    sampler = flash.client(tmp_path / "fork.jsonl", "maven-rollout-bpo", RequestQueue(tmp_path / "window"),
                           key="fixture-secret", scope="maven-fork", native=True)
    answer, _ = asyncio.run(sampler.decide("{}", "trunk0-1"))
    assert answer == dict(role="inspect", command="pwd") and len(sent) == 2 and sent[0] == sent[1]
    failure = json.loads(sampler.ledger.read_text().splitlines()[3])
    assert flash.reviewable(failure, native=True) and not flash.reviewable(failure)
    assert "private" not in sampler.ledger.read_text() and "hidden fixture" not in sampler.ledger.read_text()


@pytest.mark.parametrize("change", ["truncated", "model", "usage", "settings", "legacy"])
def test_native_hard_errors_precede_argument_review(tmp_path, monkeypatch, change):
    data = native_reply(1)
    choice = data["choices"][0]
    choice["message"]["tool_calls"] = []
    if change == "truncated":
        choice["finish_reason"] = "length"
    elif change == "model":
        data["model"] = "other"
    elif change == "usage":
        data["usage"]["total_tokens"] += 1
    elif change == "settings":
        data["reasoning_effort"] = "low"
    else:
        choice["message"]["function_call"] = {"name": "other"}
    sent = scripted_http(monkeypatch, [response(data=data)])
    sampler = flash.client(tmp_path / "fork.jsonl", "maven-rollout-bpo", RequestQueue(tmp_path / "window"),
                           key="fixture-secret", scope="maven-fork", native=True)
    with pytest.raises(epcc.AgentProviderError):
        asyncio.run(sampler.decide("{}", "trunk0-1"))
    assert len(sent) == 1 and sampler.queue.halted and "resume" not in sampler.ledger.read_text()


def test_schema_is_pinned_across_probe_dispatch_and_restart(tmp_path, monkeypatch):
    fmt = flash.payload(flash.PROBE)["response_format"]
    assert fmt == dict(type="json_schema", json_schema=dict(name="shell_decision", strict=True, schema=dict(
        type="object", additionalProperties=False, required=["action", "command"], properties=dict(
            action=dict(type="string", enum=["inspect", "prepare", "attempt", "adopt", "submit"]),
            command=dict(type=["string", "null"])))))
    assert flash.config()["format_sha256"] == identity(fmt)
    mock_epcc(monkeypatch, lambda _: pytest.fail("unexpected decision"))
    probe = client(tmp_path / "flash", "probe")
    asyncio.run(probe.decide(flash.PROBE, "probe"))
    flash.verify_probe(tmp_path)
    rows = list(map(json.loads, probe.ledger.read_text().splitlines()))
    def save():
        probe.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    rows[2]["decision_attempt"] = 2
    save()
    with pytest.raises(ValueError, match="dispatch"):
        flash.verify_probe(tmp_path)
    rows[2]["decision_attempt"] = 1
    for row in rows[2:]:
        row["body_sha256"] = identity(flash.payload(flash.PROBE, archived=flash.TEXT_TURNS))
    save()
    with pytest.raises(ValueError, match="dispatch"):
        flash.verify_probe(tmp_path)
    rows[1]["configuration"] = flash.config(archived=flash.TEXT_TURNS)
    save()
    flash.verify_probe(tmp_path, archived=flash.TEXT_TURNS)
    with pytest.raises(ValueError, match="wrong Flash probe"):
        flash.verify_probe(tmp_path)
    with pytest.raises(epcc.AgentProviderError, match="configuration"):
        client(tmp_path / "flash", "probe")


def test_wire_turns_keep_literal_commands_feedback_score_and_current_offer():
    spec = dict(prompt="task", cwd="/repo")
    earlier = dict(role="attempt", command="echo 'a'\necho b", result="exit_code=0\nstdout:\na\nb")
    score = dict(progress=dict(score=1))
    offer = dict(role="inspect", command="ls", origins=["private"])
    query = flash.prompt(spec, [earlier, score], 2, None, offer)
    system, first, action, observed = flash.payload(query)["messages"]
    assert json.loads(first["content"]) == dict(task="task", initial_directory="/repo")
    assert json.loads(action["content"]) == dict(action="attempt", command=earlier["command"])
    feedback, progress, current = [json.loads(s) for s in observed["content"].splitlines()[:3]]
    assert feedback == dict(result=earlier["result"]) and progress == score
    assert current == dict(stage=2, optional_next_command=dict(command="ls", purpose="inspect"),
                           feedback_rules=flash.FEEDBACK_RULES)
    old = flash.prompt(spec, [earlier, score], 2, None, offer, legacy_feedback=True)
    assert "feedback_rules" not in json.loads(old)
    assert all(flash.FEEDBACK_RULES not in m["content"] for m in flash.payload(flash.PROBE)["messages"])
    assert "private" not in observed["content"]


def test_syntax_offset_alone_cannot_distinguish_a_prefix_from_an_invalid_array():
    for content, first, marker in [("\n\n<private>", True, "tag"), ("[ private", False, "other")]:
        with pytest.raises(json.JSONDecodeError) as caught:
            flash.action_from_content(content, None)
        shape = flash.rejected_shape(caught.value, {})
        assert shape["json_offset"] == 2 and shape["json_expected"] == "value"
        assert shape["before_first_value"] is first and shape["json_marker"] == marker
        assert "private" not in str(shape)


def test_rejected_thinking_diagnostics_distinguish_absence_from_mismatch():
    data = reply(1)
    data["usage"]["completion_tokens_details"]["reasoning_tokens"] = 0
    data["choices"][0]["message"].pop("reasoning_content")
    assert flash.rejected_shape(ValueError(), data) == dict(model_matches=True, reasoning_observed=False,
                                                           reasoning_tokens=0)
    data.update(reasoning_effort="private", thinking={"type": "private"})
    shape = flash.rejected_shape(ValueError(), data)
    assert not shape["thinking_matches"] and not shape["effort_matches"] and "private" not in str(shape)


def test_final_content_alone_supplies_the_action_with_explicit_null():
    data = reply(1, "inspect", "pwd")
    data["choices"][0]["message"].pop("reasoning_content")
    data["usage"]["completion_tokens_details"]["reasoning_tokens"] = None
    data.update(thinking=None, reasoning_effort=None)
    answer, meta = epcc._answer(data, epcc.BRANCH_MODEL, flash_prompt=flash.PROBE)
    assert answer == dict(role="inspect", command="pwd")
    assert meta["reasoning_tokens"] is None and meta["reasoning_observed"] is False


def test_flash_attempts_survive_restarts_and_bound_internal_retries(tmp_path, monkeypatch):
    bad = reply(1)
    bad["choices"][0]["message"]["content"] = "  "
    scripted_http(monkeypatch, [response(data=bad)] * 4 + [response(503)])
    for _ in range(5):
        sampler = client(tmp_path, "graph")
        with pytest.raises(epcc.AgentProviderError):
            asyncio.run(sampler.decide("{}", "t0-1"))
    entries = list(map(json.loads, sampler.ledger.read_text().splitlines()))
    assert [e["decision_attempt"] for e in entries if e["event"] == "reserve"] == [1, 2, 3, 4, 5]
    assert entries[-1]["retry_after_ns"] == 0
    with pytest.raises(ValueError, match="request limit"):
        flash.dispatch_history([*entries, entries[2]])
    with pytest.raises(ValueError, match="changed retry"):
        flash.dispatch_history([entries[2], dict(entries[2], body_sha256="0" * 64)])


@pytest.mark.parametrize("approve", [True, False])
def test_live_review_stops_both_dispatch_and_valid_sibling_until_checked(tmp_path, monkeypatch, approve):
    sampler = client(tmp_path, "graph")
    calls, done, reviews = [], [], []
    started = asyncio.Event()
    async def send(fn, *args, **kw):
        if fn is requests.get:
            return catalog()
        calls.append(kw["json"])
        pos = len(calls)
        if pos == 3:
            started.set()
            await asyncio.sleep(0)
        await started.wait()
        data = reply(pos)
        if pos in (1, 3):
            data["choices"][0]["message"]["content"] += "\n<private>"
        return response(data=data)

    async def confirm(pending):
        assert not sampler.queue.active and not done and len(calls) == 3
        assert sorted(pending) == [2, 4] and "private" not in str(pending)
        for index in pending:
            item = pending[index]
            assert item["http_status"] == 200 and item["body_sha256"] == identity(calls[index-2])
            assert item["request_id"] == f"t{index-2}-1"
        await asyncio.sleep(0)
        reviews.append(sorted(pending))
        return approve

    async def solve(i):
        result = await sampler.decide(json.dumps({"task": i}), f"t{i}-1")
        done.append(result)

    async def run():
        return await asyncio.gather(*(solve(i) for i in range(3)), return_exceptions=True)

    monkeypatch.setattr(sampler, "_http", send)
    sampler.review = flash.ReceiptReview(confirm)
    results = asyncio.run(asyncio.wait_for(run(), timeout=3))
    assert reviews == [[2, 4]]
    if approve:
        assert len(done) == 3 and len(calls) == 5 and calls.count(calls[0]) == calls.count(calls[2]) == 2
        assert calls.count(calls[1]) == 1 and not sampler.queue.halted
    else:
        assert not done and len(calls) == 3 and sampler.queue.halted
        assert all(isinstance(r, epcc.AgentProviderError) for r in results)


@pytest.mark.parametrize("when", ["before", "during"])
def test_changed_journal_cannot_release_an_unexecuted_decision(tmp_path, monkeypatch, when):
    sampler = client(tmp_path, "graph")
    sent, reviews = [], []

    def change():
        entries = list(map(json.loads, sampler.ledger.read_bytes().splitlines()))
        entries[2]["body_sha256"] = "0" * 64
        sampler.ledger.write_text("".join(json.dumps(row) + "\n" for row in entries))

    async def send(fn, *args, **kw):
        if fn is requests.get:
            return catalog()
        sent.append(kw["json"])
        if when == "before":
            change()
        data = reply(1)
        data["choices"][0]["message"]["content"] = '{"action":"attempt" "command":"private"}'
        return response(data=data)

    async def confirm(pending):
        assert pending[2]["json_expected"] == "comma" and "private" not in str(pending)
        reviews.append(2)
        change()
        return True

    monkeypatch.setattr(sampler, "_http", send)
    sampler.review = flash.ReceiptReview(confirm)
    with pytest.raises((ValueError, epcc.AgentProviderError), match="changed"):
        asyncio.run(sampler.decide("{}", "t0-1"))
    assert sampler.queue.halted and len(sent) == 1 and reviews == ([2] if when == "during" else [])
    assert "resume" not in sampler.ledger.read_text() and "private" not in sampler.ledger.read_text()


def test_review_cannot_approve_parameter_conflicts_or_truncation():
    bad = dict(status=200, error="unverified thinking mode",
               response_shape=dict(model_matches=True, finish_reason="stop", reasoning_observed=False, reasoning_tokens=0))
    assert not flash.reviewable(bad)
    bad = dict(bad, error="JSONDecodeError", response_shape=bad["response_shape"] | dict(json_issue="empty"))
    assert flash.reviewable(bad)
    for clash in (dict(effort_matches=False), dict(thinking_matches=False), dict(model_matches=False),
                  dict(finish_reason="length")):
        assert not flash.reviewable(dict(bad, response_shape=bad["response_shape"] | clash))


@pytest.mark.parametrize("content,issue", [
    ('[{"action":"submit","command":null}]', "non_object"),
    ('{"command":null,"command":null,"action":"submit"}', "duplicate_field"),
    ('{"action":"submit"}', "missing_fields"),
    ('{"action":"private","command":null}', "unknown_action"),
    ('{"action":"submit","command":"private"}', "unexpected_command"),
    ('{"action":"adopt","command":null}', "unavailable_hint"),
    ('{"action":"attempt","command":""}', "invalid_command"),
])
def test_invalid_action_is_classified_for_review(content, issue):
    data = reply(1)
    data["choices"][0]["message"]["content"] = content
    with pytest.raises(flash.InvalidDecision) as caught:
        epcc._answer(data, epcc.BRANCH_MODEL, flash_prompt="{}")
    shape = epcc.response_shape(data) | flash.rejected_shape(caught.value, data)
    assert shape["action_issue"] == issue and "private" not in str(shape)
    assert flash.reviewable(dict(status=200, error=str(caught.value), response_shape=shape))


def test_extra_field_pauses_only_the_unexecuted_decision(tmp_path, monkeypatch):
    sampler = client(tmp_path, "bpo")
    bad = reply(2)
    bad["choices"][0]["message"]["content"] = '{"action":"submit","command":null,"private":"secret"}'
    replies = [reply(1, "inspect", "ls"), bad, reply(3, "attempt", "echo fixed"), reply(4)]
    requests_sent = scripted_http(monkeypatch, [response(data=r) for r in replies])
    reviews = []
    async def confirm(pending):
        reviews.append(pending[4]["action_issue"])
        return True

    sampler.review = flash.ReceiptReview(confirm)
    engine = Engine("rollout-bpo")
    engine.graph["origin"] = flash.ORIGIN
    asyncio.run(Rollout(engine.graph, sampler)(engine))
    ops = engine.graph["waves"][0]["paths"][0]["ops"]
    assert [op["command"] for op in ops if op["kind"] == "TOOL"] == ["ls", "echo fixed"]
    assert reviews == ["extra_fields"] and len(requests_sent) == 4 and requests_sent[1] == requests_sent[2]
    assert "private" not in sampler.ledger.read_text()
    again = client(tmp_path, "bpo")
    with pytest.raises(epcc.AgentProviderError, match="duplicate Flash decision"):
        asyncio.run(again.decide("{}", "trunk0-1"))


def test_review_cannot_extend_fifth_attempt(tmp_path, monkeypatch):
    sampler = client(tmp_path, "graph")
    bad = reply(1)
    bad["choices"][0]["message"]["content"] = "{}"
    scripted_http(monkeypatch, [response(data=bad)] * 5)
    reviews = []

    async def confirm(pending):
        reviews.append(next(iter(pending.values()))["attempt"])
        return True

    sampler.review = flash.ReceiptReview(confirm)
    with pytest.raises(epcc.AgentProviderError, match="invalid decision"):
        asyncio.run(sampler.decide("{}", "t0-1"))
    entries = list(map(json.loads, sampler.ledger.read_text().splitlines()))
    assert reviews == [1, 2, 3, 4] and sampler.queue.halted
    assert [e["attempt"] for e in entries if e["event"] == "reserve"] == [1, 2, 3, 4, 5]
    assert not any(e["event"] == "receipt" for e in entries)


def test_maven_fork_bounds_format_and_transport_retries_together(tmp_path, monkeypatch):
    label = "maven-rollout-bpo"
    sampler = flash.client(tmp_path / "fork.jsonl", label, RequestQueue(tmp_path / "queue"),
                           key="fixture-secret", scope="maven-fork")
    bad = reply(1)
    bad["choices"][0]["message"]["content"] = "{}"
    sent = scripted_http(monkeypatch, [response(data=bad), response(429, after=0)] * 2 + [response(data=bad)])
    with pytest.raises(epcc.AgentProviderError, match="invalid decision"):
        asyncio.run(sampler.decide("{}", "trunk0-1"))
    rows = list(map(json.loads, sampler.ledger.read_bytes().splitlines()))
    assert len(sent) == 5 and all(body == sent[0] for body in sent)
    assert [r["reservations"] for r in rows if r["event"] == "resume"] == [[2], [7]]
    assert sampler.queue.halted and rows[-1]["event"] == "unknown" and not rows[-1].get("review_required")
    with pytest.raises(epcc.AgentProviderError, match="configuration"):
        flash.client(sampler.ledger, label, sampler.queue, key="fixture-secret", scope="maven")
    with pytest.raises(ValueError, match="outside"):
        flash.client(tmp_path / "probe.jsonl", "probe", sampler.queue, key="fixture-secret", scope="maven-fork")


@pytest.mark.parametrize("fatal", [True, False])
def test_native_fork_waits_for_sibling_before_retry_or_stop(tmp_path, monkeypatch, fatal):
    sampler = flash.client(tmp_path / "fork.jsonl", "c4-rollout-bpo", RequestQueue(tmp_path / "queue"),
                           key="fixture-secret", scope="c4-fork", native=True)
    sent, both = [], asyncio.Event()

    async def send(fn, *args, **kw):
        if fn is requests.get:
            return catalog()
        sent.append(kw["json"])
        index = len(sent)
        data = native_reply(index)
        if index == 1:
            await both.wait()
            data["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "["
        elif index == 2:
            both.set()
            await asyncio.sleep(0)
            assert sampler.review.pending and len(sent) == 2
            if fatal:
                return response(401)
        return response(data=data)

    async def run():
        return await asyncio.gather(*(sampler.decide(json.dumps({"task": i}), f"b0p{i}-1")
                                      for i in range(2)), return_exceptions=True)

    monkeypatch.setattr(sampler, "_http", send)
    results = asyncio.run(asyncio.wait_for(run(), timeout=2))
    if fatal:
        assert all(isinstance(r, epcc.AgentProviderError) for r in results)
        assert len(sent) == 2 and sampler.queue.halted and "resume" not in sampler.ledger.read_text()
    else:
        assert all(r[0] == dict(submit=True) for r in results)
        assert len(sent) == 3 and sent[0] == sent[2] != sent[1]


@pytest.mark.parametrize("change", ["truncated", "parameters", "usage", "quota"])
def test_maven_fork_stops_on_fatal_receipts_even_with_bad_json(tmp_path, monkeypatch, change):
    sampler = flash.client(tmp_path / "fork.jsonl", "maven-rollout-bpo", RequestQueue(tmp_path / "queue"),
                           key="fixture-secret", scope="maven-fork")
    bad = reply(1)
    bad["choices"][0]["message"]["content"] = "   "
    if change == "truncated":
        bad["choices"][0]["finish_reason"] = "length"
    elif change == "parameters":
        bad["reasoning_effort"] = "low"
    elif change == "usage":
        bad["usage"]["total_tokens"] += 1
    failed = response(429, {"error": {"code": "insufficient_quota"}}) if change == "quota" else response(data=bad)
    sent = scripted_http(monkeypatch, [failed])
    with pytest.raises(epcc.AgentProviderError):
        asyncio.run(sampler.decide("{}", "trunk0-1"))
    assert len(sent) == 1 and sampler.queue.halted and "resume" not in sampler.ledger.read_text()


@pytest.mark.parametrize("policy", ["tvcache", "patr", "bpo"])
@pytest.mark.parametrize("native", [False, True], ids=["historical", "native"])
def test_unbounded_paths_are_reconstructed_and_replayed(tmp_path, monkeypatch, policy, native):
    # TVCache alone needs a long path to cross the old graph budget. The other
    # two schedulers need only one late attempt and three distinct barriers.
    def choose(data):
        if native:
            assert data["feedback_rules"].endswith(flash.STABLE_NOTE)
        history = [o for o in data["history"] if "role" in o]
        if len(history) >= (24 if policy == "tvcache" else 12):
            return "submit", None
        if data.get("optional_next_command"):
            return "adopt", None
        if len(history) in (6, 8, 10):
            return "attempt", "echo check"
        return "inspect", "pwd"
    mock_epcc(monkeypatch, choose, native=native)
    engine = Engine("rollout-" + policy)
    g = engine.graph
    g["origin"] = flash.ORIGIN
    if native:
        g.update(protocol=flash.PROTOCOL, native=True, shell_policy=flash.SHELL_POLICY, registration_digest="b"*64)
    sampler = flash.client(tmp_path / "trace.jsonl", "maven-rollout-" + policy, RequestQueue(tmp_path / "queue"),
                           key="fixture-secret", native=native)
    asyncio.run(Rollout(g, sampler)(engine))
    g["digest"] = graph_id(g)
    assert "stages" not in g["limits"]
    assert all(end in ("submitted", "prune") for end in g["endings"].values())
    ledger = sampler.ledger.read_text()
    assert "hidden fixture" not in ledger and "fixture-secret" not in ledger
    frozen = portable(g)
    assert not any(o["kind"] == "WAIT" for w in frozen["waves"] for p in w["paths"] for o in p["ops"])
    runner = Playback(frozen)
    asyncio.run(Runner.playback(runner))
    verify_events(frozen, dict(events=runner.events))
    if policy == "tvcache":
        assert len(g["turns"]["t7"]) == 25 and g["tokens"] > 20_000_000 and g["estimated_usd"] > 4
        assert g["turns"]["t7"][0]["adopt"] and len(frozen["waves"][0]["paths"]) == 1
        g["turns"]["t0"][0]["inference"]["body_sha256"] = "a"*64
        g["digest"] = graph_id(g)
        with pytest.raises(ValueError, match="changed Flash prompt"):
            validate(g)
    elif policy == "bpo":
        assert [len(g["turns"][f"trunk{i}"]) for i in range(4)] == [8, 2, 2, 1]
        assert len(g["scores"]) == 7
    else:
        assert len(g["waves"]) == 4 and len(g["turns"]["g0p0"]) == 7
        assert list(g["endings"].values()).count("prune") == 3


@pytest.mark.parametrize("change", ["tool", "disabled", "effort", "model", "usage"])
def test_no_ambiguous_or_downgraded_decision(change):
    data = reply(1)
    if change == "tool":
        data["choices"][0]["message"]["tool_calls"] = [{}]
    elif change == "disabled":
        data["thinking"] = {"type": "disabled"}
    elif change == "effort":
        data["reasoning_effort"] = "low"
    elif change == "model":
        data["model"] = "another"
    else:
        data["usage"]["total_tokens"] += 1
    with pytest.raises(ValueError):
        epcc._answer(data, epcc.BRANCH_MODEL, flash_prompt="{}")


@pytest.mark.parametrize("content,issue", [
    (" ", "empty"), ('```json\n{"action":"inspect","command":"pwd"}\n```', "fenced"),
    ('{"command":"private\ntext"}', "control_character"), (r'{"command":"private\q"}', "escape"),
    ('{"command":"private', "unterminated_string"),
])
def test_malformed_final_content_cannot_use_a_valid_reasoning_action(content, issue):
    data = reply(1, "inspect", "pwd")
    message = data["choices"][0]["message"]
    message.update(content=content, reasoning_content=message["content"])
    with pytest.raises(json.JSONDecodeError) as caught:
        epcc._answer(data, epcc.BRANCH_MODEL, flash_prompt=flash.PROBE)
    shape = flash.rejected_shape(caught.value, data)
    assert shape["json_issue"] == issue and "private" not in str(shape)


@pytest.mark.parametrize("finish,reason", [("length", "incomplete answer"), ("stop", "JSONDecodeError")])
def test_truncated_or_repeated_action_stops_queue_before_execution(tmp_path, monkeypatch, finish, reason):
    data = reply(1, "inspect", "echo unsafe-partial-output")
    choice, = data["choices"]
    choice["finish_reason"] = finish
    if finish == "stop":
        choice["message"]["content"] *= 2
    scripted_http(monkeypatch, [response(data=data)])
    engine = Engine("rollout-bpo")
    engine.graph["origin"] = flash.ORIGIN
    sampler = client(tmp_path, "bpo")
    with pytest.raises(epcc.AgentProviderError, match=reason):
        asyncio.run(Rollout(engine.graph, sampler)(engine))
    assert sampler.queue.halted and not engine.graph["waves"] and not engine.graph["turns"]["trunk0"]
    ledger = sampler.ledger.read_text()
    assert "hidden fixture" not in ledger and "unsafe-partial-output" not in ledger
    failure = json.loads(ledger.splitlines()[-1])
    assert failure["event"] == "unknown" and failure["retry_after_ns"] == 0
    shape = failure["response_shape"]
    assert shape["finish_reason"] == finish and shape["completion_tokens"] == 10000
    if finish == "stop":
        assert shape["json_issue"] == "trailing_data" and shape["suffix_kind"] == "json" and shape["repeats"]
