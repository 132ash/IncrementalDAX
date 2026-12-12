"""Offline end-to-end fixtures; never imported into the workload registry."""
import base64
import copy
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

from common import ROOT, file_sha, read_json, read_jsonl, sha256, write_json, write_jsonl
from container_driver import MockContainerDriver, execution, observation
from scripted_provider import MockDeepSeekClient, mock_response
from deepseek_client import (Budget, BudgetExceeded, DeepSeekClient, SamplingPaused,
    assert_no_secrets, endpoint_uri, estimate_cost, exact_usage, pricing_tier, read_key_file,
    redact, request_body)
from live_config import configure, task_contract
from live_records import owned_usage, parse_live_raw
from legacy_sampler import Sampler
from live_topologies import build_live_task
from validate_workloads import schema_check, validate_task


@pytest.fixture
def task(tmp_path):
    task = tmp_path / "tasks" / "new-task"
    manifest = read_json(ROOT / "tasks/pydata__xarray-6992/manifest.json")
    manifest.update(task_id=task.name, asb_config_ref=None, legacy_moti_ref=None,
        setup_checkpoint_step=None, setup_status="pending_runtime_evidence", real_trajectory_count=0,
        multi_trajectory_status="fetch_pending_network",
        legacy_trajectory_count=0, eligible_rollouts=[], recommended_primary_rollout=None,
        incremental_layer_profile=["/workspace/hot"],
        image={"reference": "offline-fixture:local", "digest": "sha256:" + sha256(b"offline-fixture:local"), "digest_type": "config"})
    write_json(task / "manifest.json", manifest)
    write_json(task / "validator.json", {"task_id": task.name, "rules": {"kind": "fixture"}, "setup_evidence": []})
    write_json(task / "assets.lock.json", {"task_id": task.name, "assets": []})
    write_json(task / "provenance.json", {"schema_version": "1.0", "task_id": task.name, "trajectories": [], "fetch_attempts": []})
    (task / "prompt.md").write_text("Inspect the fixture workspace and complete the task.\n")
    return task


def make_sampler(task, mode="independent", campaign="unit", script=None, driver=None, resume=False, **overrides):
    config = configure(overrides={"mode": mode, "num_rollouts": 2, "fanout_k": 2,
        "max_steps": 4, "steps_per_expand": 1, "depth_d": 3, "beam_width_b": 1,
        "backtrack_prob": 1., "concurrency": 1, **overrides})
    budget = Budget(config["max_total_tokens"], config["max_cost_usd"])
    client = MockDeepSeekClient(script, budget)
    driver = driver or MockContainerDriver()
    sampler = Sampler(task, campaign, config, task_contract(task, config), client, driver, resume=resume)
    return sampler, client, driver


@pytest.mark.parametrize("profile", sorted((ROOT / "profiles").glob("*.json")), ids=lambda p: p.name)
def test_profiles(profile):
    schema_check(ROOT, "sampling_profile", read_json(profile))
    assert configure(profile)["max_steps"] == 40


@pytest.mark.parametrize("mode", ["independent", "continuation", "beam_mcts"])
def test_three_modes_complete_offline(task, mode):
    sampler, client, driver = make_sampler(task, mode)
    result = sampler.run()
    assert result["complete"]
    assert not driver.containers and not driver.snapshots
    assert validate_task(task, strict=True, verify_raw=True) == (0, 0)
    directory = task / "topologies/live/unit"
    assert (directory / "grpo_cold.json").exists()
    assert (directory / "tvcache_trie.json").exists()
    if mode == "continuation":
        assert (directory / "grpo_setup.json").exists()
        bpo = read_json(directory / "bpo_tree.json")
        assert bpo["nodes"][0]["is_checkpoint"]
        assert any(raw["parent_rollout_id"] for raw in sampler.records.values())
        children = [r for r in sampler.records.values() if r["parent_rollout_id"]]
        for child in children:
            parent = sampler.records[child["parent_rollout_id"]]
            assert child["initial_messages"] == parent["messages"]
            assert child["initial_messages"][2]["reasoning_content"] == "Mock reasoning."
        assert children[0]["initial_messages"] == children[1]["initial_messages"]
    if mode == "beam_mcts":
        tree = read_json(directory / "mcts_tree.json")
        assert any(n["pruned"] for n in tree["nodes"])
        assert any(n["backtracked"] for n in tree["nodes"])
        assert max(n["generation_depth"] for n in tree["nodes"]) == 3
        assert all(n["is_checkpoint"] and n["validated"] for n in tree["nodes"])


def test_multicall_tokens_cost_and_observations_are_charged_once(task):
    script = lambda messages, rid: mock_response("printf one", "printf two", tokens=37)
    sampler, _, _ = make_sampler(task, script=script, max_steps=2)
    sampler.run()
    for raw in sampler.records.values():
        steps, sidecar = parse_live_raw(raw)
        assert [s["output_tokens"] for s in steps] == [37, 0]
        assert sidecar["steps"][1]["prompt_tokens"] == sidecar["steps"][1]["api_latency_ms"] == 0
        assert sidecar["steps"][1]["estimated_cost_usd"] == 0
    assert validate_task(task, verify_raw=True) == (0, 0)


def test_checkpoint_inside_multi_call_turn_preserves_pending_calls(task):
    sampler, client, _ = make_sampler(task, "continuation", script=lambda m, r: mock_response("one", "two"), max_steps=3)
    sampler.run()
    for raw in sampler.records.values():
        if raw["parent_rollout_id"]:
            assert raw["turns"][0]["executions"][1]
            steps, _ = parse_live_raw(raw)
            assert steps[1]["token_basis"] == "shared_turn_already_counted"
            assert steps[1]["output_tokens"] == 0
    validate_task(task, verify_raw=True)


@pytest.mark.parametrize("mode", ["independent", "continuation", "beam_mcts"])
def test_budget_stop_cleanup_resume_idempotence(task, mode):
    sampler, client, driver = make_sampler(task, mode, max_total_tokens=150)
    with pytest.raises(BudgetExceeded):
        sampler.run()
    assert not driver.containers and not driver.snapshots
    assert list((sampler.directory / "snapshots").glob("*.tar"))
    assert validate_task(task, verify_raw=True) == (0, 0)
    first_calls = owned_usage(sampler.records.values())["api_requests"]
    resumed, client2, driver2 = make_sampler(task, mode, max_total_tokens=100_000, resume=True)
    result = resumed.run()
    assert result["complete"]
    assert result["api_requests"] == first_calls + len(client2.requests)
    assert not driver2.containers and not driver2.snapshots
    assert not list((sampler.directory / "snapshots").glob("*.tar"))
    validate_task(task, verify_raw=True)
    before = {p: p.read_bytes() for p in task.rglob("*") if p.is_file()}
    again, client3, _ = make_sampler(task, mode, max_total_tokens=100_000, resume=True)
    assert again.run() == result
    assert not client3.requests
    assert before == {p: p.read_bytes() for p in task.rglob("*") if p.is_file()}


def test_resume_pending_api_response_does_not_request_or_charge_it_again(task):
    class PauseOnce(MockContainerDriver):
        def execute(self, handle, command, timeout):
            if not self.executed:
                self.executed.append("interruption")
                raise SamplingPaused("fixture execution interruption")
            return super().execute(handle, command, timeout)
    sampler, client, driver = make_sampler(task, driver=PauseOnce(), num_rollouts=1)
    with pytest.raises(SamplingPaused):
        sampler.run()
    assert len(client.requests) == 1
    # An uncertain tool execution must not silently run again.
    resumed, second, _ = make_sampler(task, resume=True, num_rollouts=1)
    with pytest.raises(SamplingPaused, match="uncertain"):
        resumed.run()
    assert not second.requests


def test_terminal_response_usage_remains_in_cost_ledger(task):
    def script(messages, rid):
        return mock_response("pwd") if len(messages) == 2 else mock_response(tokens=31)
    sampler, _, _ = make_sampler(task, script=script)
    result = sampler.run()
    assert result["completion_tokens"] == 2 * (12 + 31)
    assert sum(p["step_count"] for p in read_json(task / "provenance.json")["trajectories"]) == 2
    validate_task(task, verify_raw=True)


def test_prompt_missing_and_explicit_priority(task, tmp_path):
    config = configure()
    (task / "prompt.md").unlink()
    with pytest.raises(ValueError, match="--prompt-file"):
        task_contract(task, config)
    prompt = tmp_path / "chosen.md"
    prompt.write_text("Exact bytes\n\n")
    contract = task_contract(task, config, prompt_file=prompt)
    assert contract["task_prompt"] == "Exact bytes\n\n"


def test_resume_rejects_policy_change(task):
    sampler, _, _ = make_sampler(task)
    sampler.run()
    resumed, _, _ = make_sampler(task, resume=True, thinking="disabled")
    with pytest.raises(ValueError, match="policy"):
        resumed.run()


def mutate_source(task, fn):
    p = read_json(task / "provenance.json")
    source = next(s for s in p["trajectories"] if s["sampling_params"]["parent_rollout_id"])
    fn(source)
    write_json(task / "provenance.json", p)
    return source


def test_changed_branch_prompt_rejected_without_raw(task):
    sampler, _, _ = make_sampler(task, "continuation")
    sampler.run()
    mutate_source(task, lambda p: p["sampling_params"].update(initial_messages_sha256="e" * 64))
    with pytest.raises(ValueError, match="prompt/history"):
        validate_task(task, live_raw_cache=task / "absent")


def test_fabricated_parent_prefix_rejected_even_if_rehashed(task):
    sampler, _, _ = make_sampler(task, "continuation")
    sampler.run()
    def mutate(source):
        from common import sequence_sha
        path = task / source["normalized_path"]
        steps = read_jsonl(path)
        steps[0]["command"] = "invented shared prefix"
        write_jsonl(path, steps)
        source.update(normalized_sha256=file_sha(path), sequence_sha256=sequence_sha(steps))
    mutate_source(task, mutate)
    with pytest.raises(ValueError, match="fabricated"):
        validate_task(task, live_raw_cache=task / "absent")


def test_timing_hash_and_raw_reparse_reject_tampering(task):
    sampler, _, _ = make_sampler(task)
    sampler.run()
    p = read_json(task / "provenance.json")
    source = p["trajectories"][0]
    path = task / source["sampling_params"]["timing_sidecar_path"]
    timing = read_json(path)
    timing["steps"][0]["exec_latency_ms"] += 100
    write_json(path, timing)
    with pytest.raises(ValueError, match="timing sidecar"):
        validate_task(task)
    source["sampling_params"]["timing_sidecar_sha256"] = file_sha(path)
    write_json(task / "provenance.json", p)
    with pytest.raises(ValueError, match="cannot be reproduced"):
        validate_task(task, verify_raw=True)


@pytest.mark.parametrize("text", ["sk-this-is-a-fixture", "Bearer fixture", "api_key", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"])
def test_sensitive_artifact_rejected(task, text):
    sampler, _, _ = make_sampler(task)
    sampler.run()
    path = task / "provenance.json"
    value = read_json(path)
    value["trajectories"][0]["notes"].append(text)
    write_json(path, value)
    with pytest.raises(ValueError, match="sensitive"):
        validate_task(task)


def test_distinct_campaigns_never_share_trees_or_prompts(task):
    first, _, _ = make_sampler(task, campaign="one")
    first.run()
    old = {p: p.read_bytes() for p in (task / "topologies/live/one").glob("*.json")}
    (task / "prompt.md").write_text("A different task prompt.\n")
    second, _, _ = make_sampler(task, campaign="two")
    second.run()
    assert old == {p: p.read_bytes() for p in old}
    assert read_json(task / "manifest.json")["live_trajectory_count"] == 4
    validate_task(task, verify_raw=True)


def test_step_points_and_task_configured_stage_boundary(task):
    sampler, _, _ = make_sampler(task, "continuation", checkpoint_trigger="step_points", fork_steps=[1, 2])
    sampler.run()
    assert len([r for r in sampler.records.values() if "backbone" in r["rollout_id"]]) == 2
    validate_task(task, verify_raw=True)
    stage, _, _ = make_sampler(task, "continuation", campaign="stage", checkpoint_trigger="stage_boundary", checkpoint_probe_cmd="true")
    stage.run()
    validate_task(task, verify_raw=True)


def test_verifier_runs_in_separate_snapshot(task):
    def execute(state, command, timeout):
        if command == "verify":
            state["files"]["verifier_only"] = True
            return execution(state["cwd"], 0, b"0.75\n")
        assert "verifier_only" not in state["files"]
        return execution(state["cwd"], 0)
    config = configure(overrides={"mode": "beam_mcts", "depth_d": 2, "fanout_k": 2, "beam_width_b": 1,
        "steps_per_expand": 1, "max_steps": 3, "concurrency": 1})
    contract = task_contract(task, config, verifier_cmd="verify")
    sampler = Sampler(task, "verified", config, contract, MockDeepSeekClient(), MockContainerDriver(executor=execute))
    sampler.run()
    assert all(r["verifier_score"] == .75 and r["verifier_passed"] is False for r in sampler.records.values())
    validate_task(task, verify_raw=True)


def test_strict_utf8_output_head_tail_limit():
    result = execution("/workspace", 7, "开头".encode() + b"x" * 10_000, b"y" * 10_000 + "结尾".encode())
    out = observation(result, 100)
    assert len(out.encode()) <= 100
    assert "truncated" in out and "结尾" in out and "exit_code=7" in out
    assert result["stdout_bytes"] == 10_006
    assert len(observation(result, 1).encode()) <= 1


def test_thinking_filters_sampling_parameters_preserves_reasoning():
    config = configure(overrides={"temperature": .7, "presence_penalty": 1., "frequency_penalty": 1.})
    messages = [{"role": "assistant", "reasoning_content": "Exact fixture reasoning", "content": ""}]
    body = request_body(messages, config, .7)
    assert body["thinking"] == {"type": "enabled"} and body["reasoning_effort"] == "low"
    assert not {"temperature", "presence_penalty", "frequency_penalty"} & body.keys()
    assert body["messages"] == messages
    nonthinking = request_body(messages, configure(overrides={"thinking": "disabled"}), .3)
    assert nonthinking["temperature"] == .3 and "reasoning_effort" not in nonthinking


@pytest.mark.parametrize("date,tier", [("2026-12-07T01:00:00+00:00", "peak"), ("2026-12-07T04:00:00+00:00", "off_peak"),
    ("2026-12-07T06:00:00+00:00", "peak"), ("2026-12-07T10:00:00+00:00", "off_peak"),
    ("2026-12-12T02:00:00+00:00", "off_peak")])
def test_peak_schedule_and_cache_cost(date, tier):
    assert pricing_tier(datetime.fromisoformat(date)) == tier
    usage = exact_usage(mock_response("pwd"))
    peak = estimate_cost(usage, "deepseek-flash", "peak")
    assert peak == pytest.approx((80 * .006 + 20 * .3 + 12 * 1.2) / 1e6)
    assert estimate_cost(usage, "deepseek-flash", "off_peak") == peak / 2
    assert pricing_tier(datetime.fromisoformat(date), [date[:10]]) == "off_peak"


def test_missing_reasoning_and_cache_stats_are_null():
    response = mock_response("pwd")
    response["usage"] = {"prompt_tokens": 100, "completion_tokens": 12}
    usage = exact_usage(response)
    assert usage["reasoning_tokens"] is usage["prompt_cache_hit_tokens"] is None
    response["usage"].pop("completion_tokens")
    with pytest.raises(ValueError, match="exact"):
        exact_usage(response)


def test_transport_retries_withheld_errors_and_budget():
    attempts, sleeps = [], []
    class Response:
        status_code = 200
        def json(self):return mock_response("pwd")
    def transport(url, **kwargs):
        attempts.append(kwargs)
        if len(attempts) < 3:
            raise requests.Timeout("Bearer do-not-log-this")
        return Response()
    config = configure(overrides={"concurrency": 1})
    client = DeepSeekClient("local-secret", config, Budget(max_total_tokens=1), transport=transport, sleep=sleeps.append)
    client.complete([{"role": "user", "content": "fixture"}])
    assert len(attempts) == 3 and sleeps == [1, 2]
    assert attempts[0]["allow_redirects"] is False
    with pytest.raises(BudgetExceeded):
        client.complete([])
    client = DeepSeekClient("secret", configure(overrides={"max_retries": 0}), Budget(), transport=lambda *a, **k: (_ for _ in ()).throw(requests.Timeout("Bearer secret")))
    with pytest.raises(SamplingPaused) as error:
        client.complete([])
    assert "secret" not in str(error.value)
    assert redact({"Authorization": "Bearer secret", "text": "sk-example-secret"}) == {"Authorization": "[REDACTED]", "text": "[REDACTED]"}


def test_credentials_tracked_or_not_ignored_are_never_read(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / "deepseekAPI"
    path.write_text("fixture-secret")
    with pytest.raises(ValueError, match="ignored"):
        read_key_file(path)
    (tmp_path / ".gitignore").write_text("deepseekAPI\n")
    assert read_key_file(path) == "fixture-secret"
    subprocess.run(["git", "-C", str(tmp_path), "add", "-f", "deepseekAPI"], check=True)
    path.write_text("\udcff", errors="surrogateescape")
    with pytest.raises(ValueError, match="Git-tracked"):
        read_key_file(path)


@pytest.mark.parametrize("endpoint", ["http://example.com", "https://user:pass@example.com", "https://example.com?token=secret", "https://example.com/#secret"])
def test_endpoint_rejects_credentials(endpoint):
    with pytest.raises(ValueError):
        endpoint_uri(endpoint)


def test_dry_run_no_credentials_docker_network_or_artifacts(task):
    result = subprocess.run([str(Path(__import__('sys').executable)), str(ROOT / "tools/live_sample_rollouts.py"),
        "--task-dir", str(task), "--campaign-id", "dry", "--dry-run"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["dry_run"]
    assert not (task.parent.parent / ".artifacts").exists()


def test_real_bash_state_serialization_offline(tmp_path):
    import shlex
    from container_driver import SAVE_SHELL, STATE_DIR
    state = tmp_path / "state"
    state.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    save = SAVE_SHELL.replace(STATE_DIR, str(state))
    def run(command, cwd):
        wrapper = save + '\ncd -- ' + shlex.quote(str(cwd)) + '\n'
        wrapper += f'if test -f {state}/state.bash; then source {state}/state.bash; fi\n'
        wrapper += 'builtin eval -- ' + shlex.quote(command) + '\n'
        return subprocess.run(['bash', '--noprofile', '--norc', '-c', wrapper], capture_output=True, text=True)
    assert run("export FOO='hello world'; readonly FOO; LOCAL='local'; f() { printf '%s' \"$LOCAL\"; }; set -o pipefail", workspace).returncode == 0
    restored = run('printf "%s|%s|" "$FOO" "$#"; f; false | true', workspace)
    assert restored.stdout == 'hello world|0|local'
    assert restored.returncode == 1
    moved = run('cd ..; set -- a b; exit 7', workspace)
    assert moved.returncode == 7 and (state / 'cwd').read_text().strip() == str(tmp_path)
    assert run('printf "%s" "$#"', tmp_path).stdout == '2'


def test_docker_timeout_kills_container_and_records_actual_exit(monkeypatch):
    from types import SimpleNamespace
    from container_driver import DockerContainerDriver
    calls = []
    def runner(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=b'/workspace\n' if args[-1] == '/tmp/.idax-live-shell/cwd' else b'', stderr=b'')
    class Process:
        count = 0
        def __init__(self, *args, **kwargs):pass
        def wait(self, timeout):
            self.count += 1
            if self.count == 1:raise subprocess.TimeoutExpired('docker exec', timeout)
            return 137
    driver = DockerContainerDriver('fixture', runner=runner, process=Process)
    result = driver.execute('fixture-container', 'sleep 20', .01)
    assert result['timed_out'] and result['exit_code'] == 137
    assert ['docker', 'kill', 'fixture-container'] in calls
    assert ['docker', 'start', 'fixture-container'] in calls
    assert result['cwd'] == '/workspace'


def test_checkpoint_notice_does_not_pollute_digest_and_tags_retain_ancestors():
    from types import SimpleNamespace
    from container_driver import DockerContainerDriver
    calls = []
    def runner(args, **kwargs):
        calls.append(args)
        out = ('A Docker notice\nsha256:' + 'a'*64 + '\n').encode() if args[1] == 'commit' else b''
        return SimpleNamespace(returncode=0, stdout=out, stderr=b'')
    driver = DockerContainerDriver('fixture', runner=runner)
    digest = driver.checkpoint('container')
    assert digest == 'sha256:' + 'a'*64
    tag = calls[0][-1]
    assert tag.startswith('idax-live-checkpoint:')
    assert driver.snapshot_tags[digest] == {tag}
    driver.release_snapshot(digest)
    assert calls[-1] == ['docker', 'image', 'rm', tag]
    assert not driver.snapshots


def test_live_sampling_preserves_existing_public_legacy_and_topologies(tmp_path):
    import shutil
    from build_topologies import build_task
    source = ROOT / 'tasks/pydata__xarray-6992'
    task = tmp_path / 'tasks' / source.name
    shutil.copytree(source, task)
    (task / 'prompt.md').write_text('Offline compatibility fixture task.\n')
    original_files = {p.relative_to(task): p.read_bytes() for p in task.rglob('*') if p.is_file()}
    original_sources = read_json(task / 'provenance.json')['trajectories']
    config = configure(overrides={'max_steps': 2, 'num_rollouts': 2, 'concurrency': 1})
    contract = task_contract(task, config, image='offline-fixture:local')
    sampler = Sampler(task, 'compat', config, contract, MockDeepSeekClient(), MockContainerDriver())
    sampler.run()
    build_task(task)
    mutable = {'manifest.json', 'provenance.json', 'validator.json'}
    for relative, data in original_files.items():
        if str(relative) not in mutable:
            assert (task / relative).read_bytes() == data
    sources = read_json(task / 'provenance.json')['trajectories']
    assert sources[:len(original_sources)] == original_sources
    assert validate_task(task, strict=True) == (11, 7)


def test_exhausted_budget_starts_no_rollouts_or_containers(task):
    sampler, client, driver = make_sampler(task, max_cost_usd=0)
    with pytest.raises(BudgetExceeded):sampler.run()
    assert not client.requests and not driver.created
    assert read_json(task / 'provenance.json')['trajectories'] == []


def test_large_command_cannot_partially_publish_a_campaign(task):
    from common import MAX_BYTES
    before = (task / 'provenance.json').read_bytes()
    sampler, _, driver = make_sampler(task, script=lambda m, r: mock_response('x' * MAX_BYTES), num_rollouts=1, max_steps=1)
    with pytest.raises(ValueError, match='950 KiB'):sampler.run()
    assert (task / 'provenance.json').read_bytes() == before
    assert not list((task / 'trajectories/normalized').glob('*.jsonl'))
    assert not driver.containers and not driver.snapshots


def test_unknown_models_accept_explicit_prices_and_off_peak_stops_without_request():
    config = configure(overrides={'model': 'future-policy', 'pricing_per_million': {'cache_hit': 1, 'cache_miss': 2, 'output': 3},
                                  'off_peak_only': True})
    def no_transport(*a, **kw):pytest.fail('peak window must not issue an API request')
    client = DeepSeekClient('fixture', config, Budget(), transport=no_transport,
                           now=lambda: datetime(2026, 12, 7, 2, tzinfo=timezone.utc))
    with pytest.raises(SamplingPaused, match='peak'):client.complete([])


def test_resume_tampered_history_is_rejected_before_api(task):
    sampler, _, _ = make_sampler(task, max_total_tokens=150)
    with pytest.raises(BudgetExceeded):sampler.run()
    path = next(sampler.directory.glob('*.raw.json'))
    raw = read_json(path)
    raw['messages'][0]['content'] += 'Injected branch instruction'
    write_json(path, raw)
    resumed, client, driver = make_sampler(task, max_total_tokens=10000, resume=True)
    with pytest.raises(ValueError, match='history'):resumed.run()
    assert not client.requests and not driver.created


def test_secret_scanner_preserves_ordinary_task_specific_words():
    text = 'Run the task-specific verifier.'
    assert_no_secrets(text)
    assert redact(text) == text


def test_http_429_and_503_retry_but_400_does_not():
    class Response:
        def __init__(self, status):self.status_code = status
        def json(self):return mock_response('pwd')
    statuses = iter([429, 503, 200])
    sleeps = []
    config = configure(overrides={'max_retries': 2})
    client = DeepSeekClient('fixture', config, Budget(), transport=lambda *a, **kw: Response(next(statuses)), sleep=sleeps.append)
    assert client.complete([])['usage']['completion_tokens'] == 12
    assert sleeps == [1, 2]
    client = DeepSeekClient('fixture', config, Budget(), transport=lambda *a, **kw: Response(400), sleep=lambda _: pytest.fail('no retry'))
    with pytest.raises(SamplingPaused, match='HTTP 400'):client.complete([])
