"""Only synthetic CLI events are used here. Never load a login or start a model."""
import json

import pytest

from evaluation.workloads import codex_provider as cli
from evaluation.workloads.codex_ledger import CodexFailure
from evaluation.workloads.rollout import interpret


def receipt():
    last = json.dumps(dict(action="inspect", command="pwd"))
    events = [dict(type="thread.started", thread_id="a"), dict(type="turn.started"),
              dict(type="item.completed", item=dict(type="agent_message", text=last)),
              dict(type="turn.completed", usage=dict(input_tokens=14, cached_input_tokens=4, output_tokens=10))]
    return dict(stdout="\n".join(map(json.dumps, events)), exit_code=0, last=last+"\n", stderr="")


def test_one_decision_per_cli_with_cache_as_subset_and_no_model_guess():
    answer, meta = cli.parse(receipt())
    assert answer == dict(role="inspect", command="pwd")
    assert (meta["prompt_tokens"], meta["cache_hit_tokens"], meta["completion_tokens"]) == (14, 4, 10)
    assert meta["model_observed"] is None
    cfg = cli.provider_config()
    assert (cfg["model"], cfg["reasoning_effort"]) == ("gpt-6.1-sol", "high")
    assert cfg["request_max_retries"] == cfg["stream_max_retries"] == 0
    assert "--ephemeral" in cli.EXEC and "--ignore-user-config" in cli.EXEC and cli.EXEC[-1] == "-"
    assert {"shell_tool", "apps", "plugins", "multi_agent_v2", "view_image"} <= set(cli.DISABLE)


def test_only_the_visible_advice_can_be_adopted():
    hint = dict(command="pwd", role="inspect", origins=["t1"])
    spec = dict(prompt="test", cwd="/app")
    text = cli.prompt(spec, [], 1, 4, hint)
    assert "pwd" in text and "t1" not in text
    assert "optional_next_command" not in cli.prompt(spec, [], 1, 4, None)
    adopt = cli.decision('{"action":"adopt","command":null}')
    assert interpret(adopt, hint) == ("inspect", "pwd")
    with pytest.raises(ValueError):
        interpret(adopt, None)
    assert cli.decision('{"action":"submit","command":null}') == {"submit": True}


@pytest.mark.parametrize("answer", [
    '{"action":"submit","command":"pwd"}', '{"action":"adopt","command":"pwd"}',
    '{"action":"attempt","command":null}', '{"action":"prepare","command":"  "}',
    '{"action":"inspect","command":"pwd","command":"ls"}', '{"action":"inspect","command":"pwd","x":1}',
    '[{"action":"inspect","command":"pwd"}]', 'explanation\n{"action":"inspect","command":"pwd"}',
])
def test_ambiguous_or_unauthorized_fields(answer):
    with pytest.raises(ValueError):
        cli.decision(answer)


@pytest.mark.parametrize("change", ["tool", "progress", "extra", "no_completion", "cache", "model", "last"])
def test_no_shell_dispatch_on_ambiguous_events(change):
    r = receipt()
    rows = list(map(json.loads, r["stdout"].splitlines()))
    if change == "tool":
        rows.insert(2, dict(type="item.started", item=dict(type="command_execution")))
    elif change == "progress":
        rows[2]["item"]["phase"] = "commentary"
    elif change == "extra":
        rows.insert(2, rows[2])
    elif change == "no_completion":
        rows.pop()
    elif change == "cache":
        rows[-1]["usage"]["cached_input_tokens"] = 20
    elif change == "model":
        rows[1]["model"] = "another-model"
    elif change == "last":
        r["last"] = r["last"].replace("pwd", "ls")
    r["stdout"] = "\n".join(map(json.dumps, rows))
    with pytest.raises(ValueError):
        cli.parse(r)


@pytest.mark.parametrize("error,reason,delay", [
    ("HTTP 429 Retry-After: 3", "rate_limit", 3000000000),
    ("503 temporarily unavailable. Retry in 200ms", "unavailable", 200000000),
    ("Connection timed out", "timeout", None),
    ("retrying 1/4 HTTP 503", "unverified_retries", None),
    ("HTTP 429 usage limit", "quota", None),
    ("401 unauthorized", "authentication", None),
    ("HTTP 400 unsupported model", "configuration", None),
    ("unexpected failure", "cli_exit", None),
])
def test_cli_failure_classification(error, reason, delay):
    with pytest.raises(CodexFailure) as exc:
        cli.parse(dict(stdout="", stderr=error, last="", exit_code=1))
    assert (exc.value.reason, exc.value.retry_after_ns) == (reason, delay)


def test_reconnect_cannot_be_hidden_by_a_later_completed_turn():
    response = receipt()
    rows = response["stdout"].splitlines()
    rows.insert(2, json.dumps(dict(type="error", message="Reconnecting... waiting for network")))
    response["stdout"] = "\n".join(rows)
    with pytest.raises(CodexFailure, match="unverified_retries"):
        cli.parse(response)
    assert "features.unbounded_connection_retries=false" in cli.OPTIONS
    assert cli.provider_config(archived=True)["cli_config_sha256"] != cli.provider_config()["cli_config_sha256"]


def test_stop_reconnecting_child_before_it_can_retry():
    import sys
    # Local subprocess only. No Codex binary or credentials.
    script = """import sys, time
assert sys.stdin.read() == 'decision'
print('{"type":"error","message":"Reconnecting... waiting for network"}', flush=True)
time.sleep(5)
print('late retry')
"""
    result = cli._execute([sys.executable, "-I", "-c", script], "decision", env={})
    assert result["exit_code"] < 0 and "late retry" not in result["stdout"]
    with pytest.raises(CodexFailure, match="unverified_retries"):
        cli.parse(dict(result, last=""))
