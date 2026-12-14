"""Network-free end-to-end sampler tests using the normal v2 ASB reader."""
import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
from unittest.mock import AsyncMock

from jsonschema import Draft202012Validator
import pytest
import requests

from common import ROOT, read_json
from scripted_provider import mock_response
from live_sample_rollouts import main, metadata
from model_client import Provider, body, initial_messages, parse_payload, provider_config, tool_result
from sampling import Sampler, budgets
from task_inputs import admit, gaps
from evaluation.rollout.events import TraceState, identity, load_campaign, wait_components
from evaluation.rollout.capture_report import incomplete_report
from evaluation.rollout.replay import Replay
from evaluation.rollout.vm.guest_shell import initial_diagnostics
from evaluation.rollout.vm.transport import ShellExited
from evaluation.workloads.contracts import load_tasks, resolve_uploads


OPTIONAL_LIMITS = ("max_turns", "max_tools", "max_total_tokens", "max_cost_usd", "wall_seconds")


class Backend:
    def __init__(self):
        self.live, self.snapshots = {}, {}
        self.count = 0

    async def create(self, workload):
        self.count += 1
        self.live[self.count] = []
        return self.count

    async def exec(self, sid, step):
        command = step["command"]
        assert step["persistent"]
        if command in ("(\nsetup\n)", "(\nstage\n)", "verify"):
            code = int(not self.live[sid])
        else:
            self.live[sid].append(command)
            code = 0
        return dict(exit_code=code, stdout=str(len(self.live[sid])), stderr="")

    async def snapshot(self, sid):
        key = str(sid) + "_" + str(len(self.live[sid]))
        self.snapshots[key] = self.live[sid][:]
        return key

    async def fork(self, snapshot):
        sid = await self.create(None)
        self.live[sid] = self.snapshots[snapshot][:]
        return sid

    async def delete(self, sid):
        del self.live[sid]

    async def delete_snapshot(self, snapshot):
        del self.snapshots[snapshot]


class Response:
    def __init__(self, payload, status=200):
        self.status_code = status
        self.payload = payload

    def json(self):
        return self.payload


async def campaign(path, strategy, *, context_limit=None, tool_turns=3, completion_tokens=12, branch_turn=None, **options):
    contract = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    contract["manifest"]["execution"].update(setup_probe="setup", stage_probe="stage")
    contract["verify"] = dict(command="verify", timeout=180)
    cfg = provider_config()
    if context_limit is not None:
        cfg["max_context_tokens"] = context_limit
    limits = budgets(strategy, options)
    received = []

    async def transport(payload):
        received.append(copy.deepcopy(payload))
        await asyncio.sleep(0)
        turns = sum(m["role"] == "assistant" for m in payload["messages"])
        if turns >= tool_turns:
            return Response(mock_response())
        return Response(mock_response("printf 'x  '\n", "cat <<'EOF'\na\nEOF\n", tokens=completion_tokens))

    api = Provider(cfg, limits, transport=transport)
    backend = Backend()
    meta = metadata("sample", strategy, limits, cfg, contract, "fixture-build", branch_turn=branch_turn)
    meta["source"] = "fixture"
    result = await Sampler(backend, meta, contract, api, path).run({})
    assert not backend.live and not backend.snapshots
    raw = Path(result["campaign"]).with_name("events.jsonl").read_text()
    assert "Mock reasoning" not in raw and "reasoning_content" not in raw
    campaign = load_campaign(result["campaign"])
    replay = await asyncio.wait_for(Replay(backend, campaign, wait="zero").run({}), 2)
    assert replay["status"] == "PASS", replay["first_difference"]
    assert replay["returned_tools"] == replay["planned_tools"] == sum(e["kind"] == "TOOL" for e in campaign[1])
    assert replay["successful_rollouts"] == result["successes"]
    assert not backend.live and not backend.snapshots
    return result, campaign[1], received


def test_default_is_one_cold_path_with_one_wait_per_model_reply(tmp_path, capsys):
    assert main(["--task", "pydata__xarray-6992", "--campaign-id", "defaults"]) == 0
    config = json.loads(capsys.readouterr().out)
    assert config["strategy"] == "cold-grpo" and config["budgets"]["group_size"] == 1
    assert all(config["budgets"][key] is None for key in OPTIONAL_LIMITS)
    result, events, requests = asyncio.run(campaign(tmp_path, config["strategy"]))
    assert result["samples"] == result["peak_live_vms"] == 1
    assert [e["kind"] for e in events] == (
        ["ARRIVE", "START"] + ["MODEL_WAIT", "TOOL", "TOOL", "TURN_END"] * 3
        + ["MODEL_WAIT", "TURN_END", "TERMINAL", "VERIFY", "RETIRE"])
    assert all(a["end_ns"] <= b["start_ns"] for a, b in zip(events, events[1:]))
    waits = [e for e in events if e["kind"] == "MODEL_WAIT"]
    assert len(waits) == len(requests) == 4
    for e in waits:
        payload = e["payload"]
        assert (e["start_ns"], e["end_ns"]) == (payload["ready_ns"], payload["decision_ns"])
        assert sum(wait_components(payload).values()) == payload["observed_wait_ns"] > 0


def test_model_stops_long_default_campaign_and_replay_verifies_it(tmp_path):
    # Cross the old turn, tool, aggregate token and cost ceilings before the final reply.
    result, events, requests = asyncio.run(campaign(tmp_path, "cold-grpo", tool_turns=41, completion_tokens=50_000))
    meta = read_json(result["campaign"])
    assert all(meta["budgets"][key] is None for key in OPTIONAL_LIMITS)
    assert meta["provider_config"]["max_context_tokens"] is None
    assert meta["provider_config"]["max_completion_tokens"] is None
    assert all("max_tokens" not in payload for payload in requests)
    assert len(requests) == result["requests"] == 42
    assert sum(e["kind"] == "TOOL" for e in events) == 82
    turns = [e["payload"] for e in events if e["kind"] == "TURN_END"]
    assert len(turns) == 42 and all(t["remaining_turns"] is None and t["remaining_tools"] is None for t in turns)
    assert result["reported_tokens"] == 41 * (50_000 + 100) + 112
    assert result["estimated_cost_usd"] > 2
    assert result["samples"] == result["successes"] == 1
    assert result["terminals"][0]["terminal_reason"] == "stop"
    assert [e["kind"] for e in events[-5:]] == ["MODEL_WAIT", "TURN_END", "TERMINAL", "VERIFY", "RETIRE"]


@pytest.mark.parametrize("preset,task,strategy", [
    ("xarray-cold", "pydata__xarray-6992", "cold-grpo"),
    ("hf-cold", "hf-model-inference", "cold-grpo"),
    ("hf-setup", "hf-model-inference", "setup-prefix"),
    ("c4-cold", "reshard-c4-data", "cold-grpo"),
    ("xarray-branch", "pydata__xarray-6992", "branch-uniform"),
    ("hf-beam", "hf-model-inference", "beam-search"),
    ("c4-mcts", "reshard-c4-data", "mcts"),
])
def test_one_pilot_at_a_time(preset, task, strategy, capsys, monkeypatch):
    monkeypatch.setattr(Provider, "enable_online", lambda self: pytest.fail("credentials accessed"))
    args = ["--pilot", preset, "--campaign-id", "small"]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] and (plan["task_id"], plan["strategy"]) == (task, strategy)
    assert plan["require_prepared"] is True
    assert plan["max_context_tokens"] is None and plan["max_completion_tokens"] is None
    assert plan["completion_reserved_tokens"] == 65536
    limits = plan["budgets"]
    parallelism = 4 if preset in ("xarray-branch", "xarray-cold", "hf-cold") else 2
    assert limits["groups"] == 1 and limits["max_live_vms"] == parallelism
    assert limits["max_inflight_requests"] == parallelism
    assert limits["max_tool_output_bytes"] == 32768
    if strategy == "branch-uniform":
        assert limits["fanout"] - 1 == parallelism
    if strategy == "cold-grpo":
        assert limits["group_size"] == parallelism
    assert all(limits[key] is None for key in OPTIONAL_LIMITS)
    for override in [["--groups", "3"], ["--strategy", "mcts"], ["--task", task]]:
        with pytest.raises(SystemExit):
            main([*args, "--online", *override])


@pytest.mark.parametrize("source", [["--task", "pydata__xarray-6992"], ["--pilot", "hf-setup"]])
def test_cli_accepts_explicit_limits_only_when_positive(source, capsys):
    args = [*source, "--campaign-id", "custom", "--dry-run"]
    assert main([*args, "--max-turns", "7", "--max-tools", "15", "--max-total-tokens", "150000",
                 "--max-cost-usd", "0.25", "--wall-seconds", "90"]) == 0
    limits = json.loads(capsys.readouterr().out)["budgets"]
    assert {k: limits[k] for k in OPTIONAL_LIMITS} == dict(
        max_turns=7, max_tools=15, max_total_tokens=150000, max_cost_usd=0.25, wall_seconds=90)
    for key in OPTIONAL_LIMITS:
        with pytest.raises(SystemExit):
            main([*args, "--" + key.replace("_", "-"), "0"])


@pytest.mark.parametrize("preset,option,invalid", [
    ("xarray-branch", "repo_guidance", "c4-cold"),
    ("hf-beam", "complete_leaves", "hf-setup"),
    ("c4-mcts", "complete_leaves", "xarray-branch"),
])
def test_new_policy_options_are_explicit_and_scoped(preset, option, invalid, capsys):
    base = ["--campaign-id", "options", "--dry-run", "--pilot"]
    flag = "--" + option.replace("_", "-")
    assert main([*base, preset]) == 0
    default = json.loads(capsys.readouterr().out)
    assert default["complete_leaves"] == (option == "complete_leaves")
    assert not default["repo_guidance"]
    if option == "complete_leaves":
        assert main([*base, preset, "--no-complete-leaves"]) == 0
        assert json.loads(capsys.readouterr().out) == default | {option: False}
    assert main([*base, preset, flag]) == 0
    assert json.loads(capsys.readouterr().out) == default | {option: True}
    with pytest.raises(SystemExit):
        main([*base, invalid, flag])


def test_reasoning_effort_override_keeps_generation_unlimited(capsys):
    args = ["--pilot", "xarray-branch", "--campaign-id", "stronger", "--reasoning-effort", "high"]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["reasoning_effort"] == "high" and plan["max_completion_tokens"] is None
    assert all(plan["budgets"][key] is None for key in OPTIONAL_LIMITS)
    for extra in (["--thinking", "disabled"], ["--reasoning-effort", "invalid"]):
        with pytest.raises(SystemExit):
            main(args + extra)


def test_guidance_is_recorded_and_sent_without_changing_issue_or_oracle(tmp_path):
    task = admit(ROOT / "tasks/pydata__xarray-6992", "branch-uniform")
    cfg, limits = provider_config(), budgets("branch-uniform", dict(branch_points=1))
    args = ("guide", "branch-uniform", limits, cfg, task, "fixture")
    default, guided = metadata(*args), metadata(*args, repo_guidance=True)
    assert "repo_guidance" not in default and "complete_leaves" not in default
    assert guided["repo_guidance"] is True and guided["policy_id"] != default["policy_id"]
    assert default["system_id"] == identity(initial_messages(task["prompt"])[0]["content"])
    assert guided["system_id"] != default["system_id"]
    assert guided["task_version"] == default["task_version"]
    assert guided["prompt_id"] == default["prompt_id"]
    guided["source"] = "fixture"
    seen = []

    async def send(payload):
        msgs = payload["messages"]
        seen.append(msgs[:2])
        return Response(mock_response("pwd") if len(msgs) == 2 else mock_response())

    provider = Provider(cfg, limits, transport=send)
    result = asyncio.run(Sampler(Backend(), guided, task, provider, tmp_path).run({}))
    manifest, events = load_campaign(result["campaign"])
    assert manifest["repo_guidance"] and len(seen) == 3
    for system, user in seen:
        assert identity(system["content"]) == manifest["system_id"]
        assert "Search this checkout" in system["content"] and "xarray" not in system["content"]
        assert user == dict(role="user", content=task["prompt"])
    assert [e["payload"]["command"] for e in events if e["kind"] == "VERIFY"] == [task["verify"]["command"]] * 2


def test_leaf_policy_changes_identity_and_is_invalid_for_regular_branches():
    task = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    args = ("leaf", "beam-search", budgets("beam-search"), provider_config(), task, "fixture")
    full, diagnostic = metadata(*args), metadata(*args, complete_leaves=False)
    assert full["complete_leaves"] and diagnostic["policy_id"] != full["policy_id"]
    assert full["beam_schedule"] == "bounded-waves-v1"
    assert full["system_id"] == diagnostic["system_id"]
    with pytest.raises(ValueError, match="search strategy"):
        TraceState(full | dict(source="fixture", strategy="cold-grpo"))


def test_dynamic_tool_output_reaches_next_request_verbatim(tmp_path, monkeypatch):
    original = Backend.exec

    async def elapsed(self, sid, step):
        result = await original(self, sid, step)
        return dict(result, stdout="12 failed in 0.85s\n", stderr="pid=119\n")

    monkeypatch.setattr(Backend, "exec", elapsed)
    result, events, requests = asyncio.run(campaign(tmp_path, "cold-grpo"))
    meta = read_json(result["campaign"])
    assert "feedback_policy" not in meta and "output_guidance" not in meta
    tools = [e["payload"] for e in events if e["kind"] == "TOOL"]
    seen = [m["content"] for m in requests[-1]["messages"] if m["role"] == "tool"]
    for tool, content in zip(tools, seen, strict=True):
        assert content == "exit_code=0\nstdout:\n12 failed in 0.85s\n\nstderr:\npid=119\n"
        assert tool["feedback_id"] == identity(content)
        assert "semantic_feedback_id" not in tool and "normalized_fields" not in tool


def test_historical_guidance_remains_readable():
    meta = read_json(ROOT / "campaigns/offline-smoke/campaign.json")
    meta.update(output_guidance="reproducible-v2", feedback_policy="shell-v1")
    TraceState(meta)
    meta["output_guidance"] = "unregistered"
    assert not Draft202012Validator(read_json(ROOT.parent / "rollout/trace.schema.json")).is_valid(meta)
    with pytest.raises(ValueError, match="unsupported output guidance"):
        TraceState(meta)


@pytest.mark.parametrize("source", ["offline-cold", "offline-smoke", "cold-grpo", "setup-prefix",
                                   "branch-uniform", "beam-search", "mcts"])
def test_v2_trace_schema_accepts_frozen_campaign_and_every_event(tmp_path, source):
    schema = read_json(ROOT.parent / "rollout/trace.schema.json")
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    if source.startswith("offline-"):
        path = ROOT / "campaigns" / source / "campaign.json"
    else:
        result, _, _ = asyncio.run(campaign(tmp_path, source))
        path = Path(result["campaign"])
    manifest = read_json(path)
    validator.validate(manifest)
    lines = (path.parent / manifest["events_file"]).read_text().splitlines()
    assert len(lines) == manifest["event_count"]
    for line in lines:
        validator.validate(json.loads(line))


@pytest.mark.parametrize("strategy,count", [("cold-grpo", 8), ("setup-prefix", 8), ("branch-uniform", 7)])
def test_independent_samples_and_complete_turns(tmp_path, strategy, count):
    result, events, received = asyncio.run(campaign(tmp_path, strategy, group_size=8, fanout=4))
    assert result["samples"] == result["successes"] == count
    assert result["distinct_paths"] == 1
    assert result["peak_live_vms"] <= 4
    assert sum(e["kind"] == "START" for e in events) == (8 if strategy == "cold-grpo" else 1)
    assert sum(e["kind"] == "MODEL_WAIT" for e in events) == len(received)
    for p in received:
        if len(p["messages"]) > 2:
            assert p["messages"][2]["reasoning_content"] == "Mock reasoning."
            assert [m["tool_call_id"] for m in p["messages"][3:5]] == ["call_0", "call_1"]
    if strategy == "setup-prefix":
        assert len(received) == 1 + 3 * 8
        assert [e["payload"]["command"] for e in events if e["kind"] == "TOOL"][:2] == [
            "printf 'x  '\n", "cat <<'EOF'\na\nEOF\n"]


@pytest.mark.parametrize("strategy", ["beam-search", "mcts"])
def test_search_scores_and_selection(tmp_path, strategy):
    result, events, _ = asyncio.run(campaign(tmp_path, strategy))
    assert result["peak_live_vms"] <= 4
    assert any(e["kind"] == "SCORE" and e["payload"].get("command") for e in events)
    if strategy == "beam-search":
        assert sum(e["kind"] == "PRUNE" for e in events) == 2
    else:
        scores = [e["payload"] for e in events if e["kind"] == "SCORE" and
                  e["payload"]["source"] == "backpropagation"]
        assert scores[-1]["after"][0]["visits"] == 8


def test_truncation_never_forks_partial_reply(tmp_path):
    result, events, _ = asyncio.run(campaign(tmp_path, "branch-uniform", max_tools=1))
    assert result["samples"] == 1
    assert not any(e["kind"] in {"SNAPSHOT", "FORK"} for e in events)
    boundary = next(e["payload"] for e in events if e["kind"] == "TURN_END")
    assert boundary["truncated"] and not boundary["continuable"]
    assert boundary["call_ids"] == ["call_0"]


def test_explicit_turn_limit_still_verifies_last_complete_turn(tmp_path):
    result, events, received = asyncio.run(campaign(tmp_path, "cold-grpo", max_turns=2))
    assert len(received) == 2 and sum(e["kind"] == "TOOL" for e in events) == 4
    assert result["terminals"][0]["terminal_reason"] == "turn_limit"
    assert result["successes"] == 1


@pytest.mark.parametrize("reason,limit,options", [
    ("context_limit", "max_context_tokens", dict(context_limit=4100)),
    ("budget_exhausted", "max_cost_usd", dict(max_cost_usd=0.000001)),
    ("budget_exhausted", "max_total_tokens", dict(max_total_tokens=100)),
])
def test_admission_stop_still_judges_live_guest(tmp_path, reason, limit, options):
    result, events, received = asyncio.run(campaign(tmp_path, "cold-grpo", group_size=1, **options))
    assert received == [] and result["requests"] == 0
    assert result["terminals"][0]["terminal_reason"] == reason
    decision = next(e["payload"] for e in events if e["kind"] == "MODEL_WAIT")
    assert decision["admission"]["limit"] == limit
    assert decision["admission"]["remaining"] < decision["admission"]["requested"]
    assert result["unverified"] == 0 and result["verified_failures"] == 1
    assert [e["kind"] for e in events][-3:] == ["TERMINAL", "VERIFY", "RETIRE"]
    assert events[-2]["payload"]["verifier"]["exit_code"] == 1


@pytest.mark.parametrize("private", ["private failure detail", "Bearer test-only-secret"])
def test_failed_verifier_feedback_is_local_and_credential_checked(tmp_path, private):
    class FailedTest(Backend):
        async def exec(self, sid, step):
            assert step["command"] == "verify"
            return dict(exit_code=1, stdout=private + "\n12 failed in 3.50s\n", stderr="")

    cfg = provider_config()
    limits = budgets("cold-grpo", dict(group_size=1))
    contract = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    contract["verify"] = dict(command="verify", timeout=10)
    meta = metadata("verify-test", "cold-grpo", limits, cfg, contract, "fixture")
    meta["source"] = "fixture"
    api = Provider(cfg, limits, transport=AsyncMock(return_value=Response(mock_response())))
    result = asyncio.run(Sampler(FailedTest(), meta, contract, api, tmp_path).run({}))
    journal = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    row, = [r for r in journal if r["operation"] == "tool_returned"]
    assert row["purpose"] == "verify" and row["result"]["exit_code"] == 1
    verify, = [e["payload"] for e in load_campaign(result["campaign"])[1] if e["kind"] == "VERIFY"]
    assert verify["verifier"]["pytest"] == {"failed": 12}
    if private.startswith("Bearer"):
        assert row["verifier_feedback_withheld"] and private not in json.dumps(journal)
    else:
        assert private in row["verifier_feedback"]
    assert private not in (tmp_path / "frozen/events.jsonl").read_text()
    assert private not in json.dumps(result) and result["verified_failures"] == 1


def test_both_adapters_reject_unpaired_calls_and_private_state_stays_local():
    cfg = provider_config()
    data = mock_response("pwd", "pwd")
    data["choices"][0]["message"]["tool_calls"][1]["id"] = "call_0"
    with pytest.raises(ValueError):
        parse_payload(data, cfg)
    cfg.update(provider="openai", model="response-model", max_completion_tokens=4096)
    del cfg["thinking"]
    session = [{"type": "reasoning", "encrypted_content": "private"},
               {"type": "function_call", "name": "bash", "arguments": '{"command":"pwd"}', "call_id": "c"}]
    p = dict(model=cfg["model"], output=session, status="completed",
             usage=dict(input_tokens=24, output_tokens=3, input_tokens_details={"cached_tokens": 14}))
    items, calls, finish, usage = parse_payload(p, cfg)
    assert finish == "tool_calls" and calls == [("c", "pwd")]
    assert usage["prompt_cache_miss_tokens"] == 10
    request = body(items + [tool_result("openai", "c", "/app")], cfg)
    assert request["store"] is False and request["input"][0]["encrypted_content"] == "private"
    p["output"].append(p["output"][-1])
    with pytest.raises(ValueError):
        parse_payload(p, cfg)


def test_reservations_timeline_and_no_retry_on_uncertain_timeout():
    async def run():
        clock = [0]
        calls = []
        async def transport(payload):
            calls.append(payload)
            clock[0] += 5
            if len(calls) == 1:
                return Response(None, 429)
            if len(calls) == 2:
                return Response(mock_response())
            raise requests.Timeout("private")
        async def sleep(_):
            clock[0] += 100
        api = Provider(provider_config(), budgets("cold-grpo"), transport=transport, sleep=sleep)
        reply = await api.decide([], "a", lambda: clock[0])
        assert wait_components(reply.metadata) == dict(request_ns=10, queue_ns=0, backoff_ns=100, processing_ns=0)
        assert api.tokens == 112
        api.budgets["max_total_tokens"] = 10
        assert (await api.decide([], "b", lambda: clock[0])).metadata["finish_reason"] == "budget_exhausted"
        api.budgets["max_total_tokens"] = 1000000
        assert (await api.decide([], "c", lambda: clock[0])).metadata["finish_reason"] == "indeterminate"
        assert len(calls) == 3
    asyncio.run(run())


def test_cli_rejects_non_upstream_and_unready_inputs_before_key(monkeypatch):
    monkeypatch.setattr(Provider, "enable_online", lambda self: pytest.fail("credentials accessed"))
    for opts in (["--backend", "idax-full"], ["--backend", "overlaybd-preserve"], []):
        with pytest.raises(SystemExit):
            main(["--task", "duckdb__duckdb-23413", "--campaign-id", "x", "--online", *opts])
    assert main(["--task", "pydata__xarray-6992", "--campaign-id", "x"]) == 0
    assert "setup probe" in gaps(ROOT / "tasks/pydata__xarray-6992", strategy="setup-prefix")
    assert len(load_tasks()) == 19


def test_sqlite_checks_other_rows_and_isolation(tmp_path):
    path = ROOT / "tasks/SQLite_494/verify.py"
    spec = importlib.util.spec_from_file_location("verify_sqlite", path)
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    before = tmp_path / "template"
    with sqlite3.connect(before) as db:
        db.execute("PRAGMA page_size=1024")
        db.execute("PRAGMA journal_mode=wal")
        db.execute("CREATE TABLE Player_Attributes(id INTEGER PRIMARY KEY, player_api_id, date, overall_rating)")
        db.executemany("INSERT INTO Player_Attributes VALUES(NULL,?,?,?)",
                       [(player, date, 90) for player, date in check.UPDATES] + [(1, "date", 2)])
    db.close()
    left, right = tmp_path / "left", tmp_path / "right"
    for dest in (left, right):
        shutil.copyfile(before, dest)
        with sqlite3.connect(dest) as db:
            db.executemany("UPDATE Player_Attributes SET overall_rating=? WHERE player_api_id=? AND date=?",
                           [(rating, *key) for key, rating in check.UPDATES.items()])
    with sqlite3.connect(left) as db:
        db.execute("UPDATE Player_Attributes SET overall_rating=0 WHERE player_api_id=1")
    with pytest.raises(ValueError, match="unrelated"):
        check.verify(before, left, rows=3)
    assert check.verify(before, right, rows=3)["unchanged"] == 1
    with pytest.raises(ValueError):
        resolve_uploads([dict(cache_key="../outside", destination="/tmp/exfiltrate")], tmp_path)


def test_cache_stays_private_after_first_nonlisted_command(tmp_path):
    result, _, _ = asyncio.run(campaign(tmp_path, "cold-grpo", max_live_vms=1, group_size=2))
    metadata, events = load_campaign(result["campaign"])
    metadata["cache_policy"] = dict(deterministic=True, allowed_commands=["printf 'x  '\n"])
    replay = asyncio.run(Replay(Backend(), (metadata, events), wait="zero", cache=True).run({}))
    assert replay["status"] == "PASS", replay["first_difference"]
    assert replay["cache"]["hits"] == 1
    assert replay["cache"]["bypasses"] == 10
    assert replay["cache"]["captures"] == 0
    metadata["source"] = "live_llm"
    metadata["cache_policy"].pop("allowed_commands")
    with pytest.raises(ValueError, match="allowed_commands"):
        Replay(Backend(), (metadata, events), wait="zero", cache=True)


def test_group_release_is_causal_and_concurrency_is_bounded(tmp_path):
    result, events, _ = asyncio.run(campaign(tmp_path, "cold-grpo", groups=2, group_size=3, max_live_vms=2))
    assert result["samples"] == 6
    assert set(result["zero_variance_groups"]) == {"g0", "g1"}
    roots = [e for e in events if e["kind"] == "ARRIVE" and e["group_id"] == "g1"]
    assert roots and all(len(e["after"]) == 3 for e in roots)
    assert 0 < result["mean_live_vms"] <= 2
    assert 0 < result["mean_inflight_requests"] <= 2
    assert result["reported_tokens"] > 0
    assert result["duplicate_fraction_by_group"]["g0"] == pytest.approx(2 / 3)


def test_setup_without_boundary_has_no_conditional_samples(tmp_path):
    result, events, _ = asyncio.run(campaign(tmp_path, "setup-prefix", max_tools=1))
    assert not result["samples"] and result["setup_not_covered"] == ["g0"]
    assert not any(e["kind"] == "FORK" for e in events)


def test_parallel_beams_have_room_for_active_candidates(tmp_path):
    opts = dict(groups=2, max_active_groups=2, width=2)
    with pytest.raises(ValueError, match="per group"):
        budgets("beam-search", dict(opts, max_live_vms=5))
    result, _, _ = asyncio.run(campaign(tmp_path, "beam-search", max_live_vms=6, **opts))
    assert result["peak_live_vms"] <= 6


def test_interrupted_command_retains_journal_and_cleans_up(tmp_path):
    class BrokenBackend(Backend):
        async def exec(self, sid, step):
            raise ConnectionError("contact lost")
    async def transport(payload):
        return Response(mock_response("make"))
    cfg = provider_config()
    limits = budgets("cold-grpo", dict(group_size=2))
    contract = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    meta = metadata("sample", "cold-grpo", limits, cfg, contract, "fixture")
    meta["source"] = "fixture"
    backend = BrokenBackend()
    sampler = Sampler(backend, meta, contract, Provider(cfg, limits, transport=transport), tmp_path)
    with pytest.raises(ExceptionGroup):
        asyncio.run(sampler.run({}))
    assert not backend.live and not (tmp_path / "frozen").exists()
    rows = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert sum(row["operation"] == "tool_indeterminate" for row in rows) == 2


@pytest.mark.parametrize("sibling_status", [200, 503, 504])
def test_shell_loss_drains_sent_requests_without_resending_or_sealing(tmp_path, sibling_status):
    started, lost = asyncio.Event(), asyncio.Event()
    sent, tools = [], []
    command = "set -e\ncmp -s a b\ntouch unexpected"

    class BrokenShell(Backend):
        async def exec(self, sid, step):
            tools.append(step["command"])
            lost.set()
            diag = dict(initial_diagnostics(), stage="executing", command_started=True,
                        errexit=True, shell_exit_code=1, channel="process", fault="exit")
            failure = ShellExited("shell_exited:process:exit_code=1", diag)
            failure.rpc_phase = "decode"
            raise failure

    async def transport(payload):
        sent.append(payload)
        if len(sent) == 1:
            await started.wait()
            return Response(mock_response(command))
        started.set()
        await lost.wait()
        return Response(mock_response("must not run"), status=sibling_status)

    cfg = provider_config()
    limits = budgets("cold-grpo", dict(group_size=3, max_inflight_requests=2))
    contract = admit(ROOT / "tasks/reshard-c4-data", "cold-grpo")
    meta = metadata("shell-test", "cold-grpo", limits, cfg, contract, "fixture")
    meta["source"] = "fixture"
    api = Provider(cfg, limits, transport=transport, sleep=lambda _: pytest.fail("unexpected retry backoff"))
    backend = BrokenShell()
    sampler = Sampler(backend, meta, contract, api, tmp_path)
    with pytest.raises(ExceptionGroup) as failure:
        asyncio.run(asyncio.wait_for(sampler.run({}), 2))
    assert failure.value.subgroup(ShellExited)
    assert tools == [command] and len(sent) == 2
    assert api.halted and not api.active and not backend.live and not backend.snapshots
    assert api.indeterminate is (sibling_status == 504)
    assert not (tmp_path / "frozen").exists() and not (tmp_path / "resume.json").exists()
    journal = (tmp_path / "journal.jsonl").read_text()
    assert "Mock reasoning" not in journal and "request_indeterminate" not in journal
    rows = [json.loads(line) for line in journal.splitlines()]
    intent, = [r for r in rows if r["operation"] == "tool_intent"]
    assert intent["command"] == command and intent["command_id"] == identity(command)
    error, = [r for r in rows if r["operation"] == "tool_indeterminate"]
    assert error["error"] == "shell_exited:process:exit_code=1" and error["turn"] == 1
    report = incomplete_report(tmp_path)
    assert command not in json.dumps(report) and not report["sealed"]
    assert report["interruptions"][0]["shell_diagnostics"]["errexit"] is True
    assert report["interruptions"][0]["rpc_phase"] == "decode"
    assert report["branches"]["g0-r1"]["without_receipt"] == dict(tool=1, request=0)
    assert sampler.failure_diagnostics()["interrupted"][0]["active_requests"] == 1
    replies = {r["branch"]: r["request"] for r in rows if r["operation"] == "request_returned"}
    assert len(replies) == 3 and replies["g0-r3"]["attempts"] == []
    assert [a["status"] for a in replies["g0-r2"]["attempts"]] == [sibling_status]
    if sibling_status == 200:
        assert api.tokens == 224
        assert api.cost == pytest.approx(sum(r["estimated_cost_usd"] for r in replies.values() if r["attempts"]))
    elif sibling_status == 503:
        assert api.tokens == 112
    else:
        assert api.tokens > 224


def test_restore_loss_drains_other_groups_before_releasing_snapshots(tmp_path):
    lost = asyncio.Event()
    restores, release_order = [], []

    class BrokenRestore(Backend):
        async def fork(self, snapshot):
            restores.append(snapshot)
            if len(restores) == 3:
                lost.set()
                raise ShellExited("shell_exited:process:signal=9")
            return await super().fork(snapshot)

        async def delete_snapshot(self, snapshot):
            release_order.append((len(self.live), api.active))
            await super().delete_snapshot(snapshot)

    async def transport(payload):
        if len(payload["messages"]) == 2:
            return Response(mock_response("prepare"))
        await lost.wait()
        # Let one group's cancelled fanout finish before the final receipt.
        if api.active == 1:
            for _ in range(3):
                await asyncio.sleep(0)
        return Response(mock_response("must not run"))

    cfg = provider_config()
    limits = budgets("setup-prefix", dict(groups=4, max_active_groups=3, group_size=1))
    contract = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    contract["manifest"]["execution"]["setup_probe"] = "setup"
    meta = metadata("restore-test", "setup-prefix", limits, cfg, contract, "fixture")
    meta["source"] = "fixture"
    api = Provider(cfg, limits, transport=transport)
    backend = BrokenRestore()
    sampler = Sampler(backend, meta, contract, api, tmp_path)
    with pytest.raises(ExceptionGroup) as failure:
        asyncio.run(asyncio.wait_for(sampler.run({}), 2))
    assert failure.value.subgroup(ShellExited)
    assert release_order == [(0, 0)] * 3 and sampler.next_group == 3
    assert not backend.live and not backend.snapshots and not (tmp_path / "frozen").exists()
    journal = (tmp_path / "journal.jsonl").read_text()
    assert "fork_indeterminate" in journal and "request_indeterminate" not in journal
    assert journal.count("request_returned") == 5 and "must not run" not in journal


def paused_group(path):
    from group_resume import publish_pause
    cfg = provider_config()
    limits = budgets("setup-prefix", dict(groups=4, max_active_groups=2, group_size=2, max_total_tokens=1000000))
    contract = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    contract["manifest"]["execution"].update(setup_probe="setup")
    contract["verify"] = dict(command="verify", timeout=180)
    meta = metadata("resume-test", "setup-prefix", limits, cfg, contract, "fixture-build")
    meta.update(source="fixture", sampling_config_id="a")
    requests = []

    async def transport(payload):
        requests.append(payload)
        await asyncio.sleep(0)
        reply = mock_response("pwd") if len(payload["messages"]) == 2 else mock_response()
        reply["system_fingerprint"] = "v1"
        return Response(reply)

    def sampler(**opts):
        return Sampler(Backend(), meta, contract, Provider(cfg, limits, transport=transport), path, **opts)

    initial = sampler(pause_after=2)
    result = asyncio.run(initial.run({}))
    assert result["status"] == "PAUSED" and result["samples"] == 4
    assert len(requests) == 6 and not (path / "frozen").exists()
    with pytest.raises(ValueError, match="cleanup"):
        publish_pause(initial, result)
    publish_pause(initial, dict(result, service_cleanup={"verified": True}))
    return meta, sampler, requests, result


def test_resume_only_admits_new_groups_and_restores_budget_and_clock(tmp_path):
    from group_resume import campaign_lock, read_pause
    meta, factory, requests, first = paused_group(tmp_path)
    with campaign_lock(tmp_path, True):
        with pytest.raises(ValueError, match="another collector"):
            with campaign_lock(tmp_path, True):
                pytest.fail("concurrent entry")
        sampler = factory(resume=read_pause(tmp_path, meta))
        assert sampler.api.tokens == first["reported_tokens"]
        assert sampler.api.cost == first["estimated_cost_usd"]
        assert sampler.api.fingerprint == "v1"
        result = asyncio.run(sampler.run({}))
    assert len(requests) == 12 and result["reported_tokens"] == 2 * first["reported_tokens"]
    assert result["estimated_cost_usd"] == pytest.approx(2 * first["estimated_cost_usd"])
    assert result["completed_groups"] == 4 and result["samples"] == 8
    campaign = load_campaign(result["campaign"])
    segments = campaign[0]["clock_segments"]
    assert len(segments) == 2 and segments[1]["start_ns"] == first["elapsed_ns"]
    new_events = campaign[1][segments[1]["first_seq"]:]
    assert {e["group_id"] for e in new_events} == {"g2", "g3"}
    assert all(e["after"] for e in new_events if e["kind"] == "ARRIVE")
    replay = asyncio.run(Replay(Backend(), campaign, wait="zero").run({}))
    assert replay["status"] == "PASS" and replay["successful_rollouts"] == 8
    with pytest.raises(ValueError, match="sealed"):
        read_pause(tmp_path, meta)


@pytest.mark.parametrize("operation", ["tool_intent", "request_intent", "snapshot_intent", "clock_segment"])
def test_indeterminate_or_mismatched_pause_is_rejected(tmp_path, operation):
    from group_resume import read_pause
    meta, _, requests, _ = paused_group(tmp_path)
    for field, value in (("backend", "idax-full"), ("build_id", "other"), ("sampling_config_id", "b"),
                         ("strategy", "mcts"), ("budgets", dict(meta["budgets"], max_live_vms=3))):
        with pytest.raises(ValueError, match="changed"):
            read_pause(tmp_path, dict(meta, **{field: value}))
    with pytest.raises(ValueError, match="new group"):
        read_pause(tmp_path, meta, pause_after=2)
    with (tmp_path / "journal.jsonl").open("a") as file:
        file.write(json.dumps(dict(operation=operation)) + "\n")
    with pytest.raises(ValueError, match="indeterminate"):
        read_pause(tmp_path, meta)
    assert len(requests) == 6


def test_cli_resume_checks_effective_config_before_provider_and_vm(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    import live_sample_rollouts
    from evaluation.rollout import matrix, runtime

    enables, measurements = [], []
    target = dict(build_id="original", drop_host_caches=False)
    host = dict(hostname="collector", kernel="v1")
    def enable(provider):
        enables.append(provider.cfg["model"])
        async def transport(payload):
            return Response(mock_response())
        provider.transport = transport

    async def run_case(case, workload, plan, target, directory, engine_factory):
        measurements.append(directory)
        assert case["config_id"] and case["backend"] == "agentenv-upstream"
        sampler = engine_factory(Backend(), None)
        assert sampler.meta["host"] == host
        assert sampler.meta["host_id"] == case["host_id"] == identity(host)
        result = await sampler.run(workload)
        return dict(result, service_cleanup={"verified": True})

    monkeypatch.setattr(live_sample_rollouts, "REPO", tmp_path)
    monkeypatch.setattr(Provider, "enable_online", enable)
    monkeypatch.setattr(runtime, "resolve_target", lambda backend, cfg: dict(cfg, **target))
    monkeypatch.setattr(matrix, "host_identity", lambda: host.copy())
    monkeypatch.setitem(sys.modules, "evaluation_runtime", SimpleNamespace(run_case=run_case))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake")
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    args = ["--task", "pydata__xarray-6992", "--campaign-id", "cli-test", "--online", "--groups", "3"]
    assert main([*args, "--pause-after-groups", "1"]) == 0
    with pytest.raises(SystemExit):
        main([*args, "--resume", "--group-size", "2"])
    assert len(enables) == len(measurements) == 1
    for option in (["--a-damon", "off"], ["--a-direct-io", "on"]):
        with pytest.raises(SystemExit):
            main([*args, "--resume", *option])
    target["drop_host_caches"] = True
    with pytest.raises(SystemExit):
        main([*args, "--resume"])
    target["drop_host_caches"] = False
    assert len(enables) == len(measurements) == 1
    target["build_id"] = "new"
    with pytest.raises(SystemExit):
        main([*args, "--resume"])
    assert len(enables) == len(measurements) == 1
    target["build_id"] = "original"
    host["hostname"] = "different-host"
    with pytest.raises(SystemExit):
        main([*args, "--resume"])
    assert len(enables) == len(measurements) == 1
    host["hostname"] = "collector"
    assert main([*args, "--resume"]) == 0
    assert len(enables) == len(set(measurements)) == 2
    with pytest.raises(SystemExit):
        main([*args, "--resume"])
    assert len(enables) == 2


def test_bpo_includes_trunk_and_reuses_selected_history(tmp_path):
    result, events, sent = asyncio.run(campaign(tmp_path, "bpo", branch_turn=2,
                                               max_snapshots=1, group_size=4))
    assert result["successes"] == result["samples"] == 4
    assert result["peak_live_vms"] == 3
    snaps = [e for e in events if e["kind"] == "SNAPSHOT"]
    assert len(snaps) == 1 and snaps[0]["turn_id"] == 2
    selected, = [e for e in events if e["kind"] == "SELECT"]
    assert events[selected["seq"]-1]["kind"] == "RETIRE"
    children = [e for e in events if e["kind"] == "FORK"]
    assert len(children) == 3
    for child in children:
        assert selected["event_id"] in child["after"]
        assert child["payload"]["history_id"] == snaps[0]["payload"]["history_id"]
    assert len(sent) == 4 + 3*2
    assert sum(c["messages"] == sent[2]["messages"] for c in sent) == 4


def test_bpo_early_answer_never_creates_a_fake_checkpoint(tmp_path):
    result, events, _ = asyncio.run(campaign(tmp_path, "bpo", branch_turn=4, group_size=4))
    assert result["samples"] == 1
    assert not any(e["kind"] in ("FORK", "SNAPSHOT") for e in events)


def test_dag4_guide_preserves_issue_and_oracle(capsys):
    task = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    args = ["--task", "pydata__xarray-6992", "--campaign-id", "four", "--group-size", "4"]
    assert main([*args, "--dag-guide", "--dry-run"]) == 0
    guide = json.loads(capsys.readouterr().out)["guide"]
    assert len(guide["prefix"]) == 2
    msgs = initial_messages(task["prompt"], guide=guide)
    assert msgs[1]["content"] == task["prompt"]
    assert all(c in msgs[0]["content"] for c in guide["prefix"])
    recipe = ("test", "cold-grpo", budgets("cold-grpo"), provider_config(), task, "fixture")
    old, new = metadata(*recipe), metadata(*recipe, guide=guide)
    assert new["system_id"] == identity(msgs[0]["content"]) != old["system_id"]
    assert new["policy_id"] != old["policy_id"]
    assert (new["prompt_id"], new["task_version"]) == (old["prompt_id"], old["task_version"])
    with pytest.raises(SystemExit):
        main([*args, "--branch-turn", "2"])
    with pytest.raises(SystemExit):
        main([*args, "--strategy", "bpo"])
    assert main([*args, "--strategy", "bpo", "--branch-turn", "2"]) == 0
