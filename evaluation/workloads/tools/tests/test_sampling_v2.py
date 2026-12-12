"""Network-free end-to-end sampler tests using the normal v2 ASB reader."""
import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3

from jsonschema import Draft202012Validator
import pytest
import requests

from common import ROOT, read_json
from scripted_provider import mock_response
from live_sample_rollouts import main, metadata
from model_client import OUTPUT_GUIDANCE, Provider, body, parse_payload, provider_config, tool_result
from sampling import Sampler, budgets
from task_inputs import admit, gaps
from evaluation.rollout.events import identity, load_campaign, wait_components
from evaluation.rollout.replay import Replay
from evaluation.workloads.contracts import load_tasks, resolve_uploads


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


async def campaign(path, strategy, *, context_limit=None, output_guidance=None, **options):
    contract = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    contract["manifest"]["execution"].update(setup_probe="setup", stage_probe="stage")
    contract["verify"] = dict(command="verify", timeout=180)
    cfg = provider_config()
    if context_limit is not None:
        cfg["max_context_tokens"] = context_limit
    limits = budgets(strategy, dict(max_total_tokens=1000000, **options))
    received = []

    async def transport(payload):
        received.append(copy.deepcopy(payload))
        await asyncio.sleep(0)
        turns = sum(m["role"] == "assistant" for m in payload["messages"])
        if turns >= 3:
            return Response(mock_response())
        return Response(mock_response("printf 'x  '\n", "cat <<'EOF'\na\nEOF\n"))

    api = Provider(cfg, limits, transport=transport)
    backend = Backend()
    meta = metadata("sample", strategy, limits, cfg, contract, "fixture-build",
                    output_guidance=output_guidance)
    meta["source"] = "fixture"
    result = await Sampler(backend, meta, contract, api, path).run({})
    assert not backend.live and not backend.snapshots
    raw = Path(result["campaign"]).with_name("events.jsonl").read_text()
    assert "Mock reasoning" not in raw and "reasoning_content" not in raw
    campaign = load_campaign(result["campaign"])
    replay = await asyncio.wait_for(Replay(backend, campaign, wait="zero").run({}), 2)
    assert replay["status"] == "PASS", replay["first_difference"]
    assert replay["successful_rollouts"] == result["successes"]
    assert not backend.live and not backend.snapshots
    return result, campaign[1], received


def test_output_guidance_changes_only_system_prompt_and_sampling_identity(tmp_path):
    original, _, baseline = asyncio.run(campaign(tmp_path / "plain", "setup-prefix", group_size=2))
    guided, _, requests = asyncio.run(campaign(tmp_path / "guided", "setup-prefix", group_size=2,
                                               output_guidance="reproducible-v1"))
    plain = read_json(original["campaign"])
    meta = read_json(guided["campaign"])
    assert "output_guidance" not in plain
    assert meta["output_guidance"] == "reproducible-v1"
    assert meta.get("feedback_policy", "strict") == "strict"
    assert meta["policy_id"] != plain["policy_id"] and meta["system_id"] != plain["system_id"]
    assert meta["prompt_id"] == plain["prompt_id"] and meta["task_version"] == plain["task_version"]
    for old, new in zip(baseline, requests, strict=True):
        before, after = old["messages"], new["messages"]
        assert before[1:] == after[1:]
        assert after[0]["content"] == before[0]["content"] + " " + OUTPUT_GUIDANCE["reproducible-v1"]
        assert meta["system_id"] == identity(after[0]["content"])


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
    result, events, received = asyncio.run(campaign(tmp_path, strategy, fanout=4))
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


@pytest.mark.parametrize("reason,options", [
    ("context_limit", dict(context_limit=4100)),
    ("budget_exhausted", dict(max_cost_usd=0.000001)),
])
def test_admission_stop_still_judges_live_guest(tmp_path, reason, options):
    result, events, received = asyncio.run(campaign(tmp_path, "cold-grpo", group_size=1, **options))
    assert received == [] and result["requests"] == 0
    assert result["terminals"][0]["terminal_reason"] == reason
    decision = next(e["payload"] for e in events if e["kind"] == "MODEL_WAIT")
    assert decision["admission"]["limit"] == ("max_cost_usd" if reason == "budget_exhausted"
                                                else "max_context_tokens")
    assert decision["admission"]["remaining"] < decision["admission"]["requested"]
    assert result["unverified"] == 0 and result["verified_failures"] == 1
    assert [e["kind"] for e in events][-3:] == ["TERMINAL", "VERIFY", "RETIRE"]


def test_both_adapters_reject_unpaired_calls_and_private_state_stays_local():
    cfg = provider_config()
    data = mock_response("pwd", "pwd")
    data["choices"][0]["message"]["tool_calls"][1]["id"] = "call_0"
    with pytest.raises(ValueError):
        parse_payload(data, cfg)
    cfg.update(provider="openai", model="response-model")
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
    args = ["--task", "pydata__xarray-6992", "--campaign-id", "cli-test", "--online",
            "--groups", "3", "--group-size", "1", "--feedback-policy", "shell-v1"]
    assert main([*args, "--pause-after-groups", "1"]) == 0
    with pytest.raises(SystemExit):
        main([*args, "--resume", "--output-guidance", "reproducible-v1"])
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
