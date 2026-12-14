import json
import pytest

from parsers import parse_atif, parse_dsh, parse_envbench, parse_miniswe, parse_omp, parse_repolauch


def jsonl(rows):
    return "\n".join(json.dumps(r) for r in rows).encode()


def test_usage_counted_once_and_write_content_preserved():
    rows = [{"type": "session", "cwd": "/app"}, {"type": "message_end", "message": {
        "role": "assistant", "model": "unit-model", "usage": {"output": 27}, "content": [
            {"type": "toolCall", "name": "bash", "arguments": {"command": "echo hi"}},
            {"type": "toolCall", "name": "write", "arguments": {"path": "/app/a", "content": "a\n\nb\n"}}]}}]
    steps, _ = parse_omp(jsonl(rows))
    assert [s["output_tokens"] for s in steps] == [27, 0]
    assert steps[1]["content_inline"] == "a\n\nb\n"
    assert steps[1]["tool"] == "write_file"


def test_terminal_waits_and_ctrl_c_are_not_bash():
    raw = {"steps": [{"source": "agent", "message": "wait", "metrics": {"completion_tokens": 9}, "tool_calls": [
        {"function_name": "bash_command", "arguments": {"keystrokes": "", "duration": 2}},
        {"function_name": "bash_command", "arguments": {"keystrokes": "C-c", "duration": 1}}]}]}
    steps, _ = parse_atif(json.dumps(raw).encode())
    assert [s["tool"] for s in steps] == ["terminal_input"] * 2
    assert steps[0]["arguments"]["keystrokes"] == ""
    assert sum(s["output_tokens"] for s in steps) == 9


def test_dsh_does_not_double_count_message_and_execution_event():
    rows = [{"type": "assistant/message", "data": {"message": {"content": []}, "usage": {"outputTokens": 42}}},
            {"type": "tool/call", "data": {"name": "bash", "arguments": '{"command":"false"}'}},
            {"type": "tool/result", "data": {"exit_code": 1}}]
    steps, _ = parse_dsh(jsonl(rows))
    assert len(steps) == 1 and steps[0]["command"] == "false"
    assert steps[0]["output_tokens"] == 42
    assert steps[0]["expected_exit_code"] is None  # no fabricated success


def test_envbench_unknown_tool_is_retained():
    rows = [{"messages": [{"message_type": "ai", "message_content": {"tool_calls": [
        {"name": "install_packages", "args": {"packages": ["jdk"]}}]},
        "response_metadata": {"model_name": "unit-model", "token_usage": {"completion_tokens": 8}}}]}]
    steps, _ = parse_envbench(jsonl(rows))
    assert steps[0]["tool"] == "tool_call"
    assert "command" not in steps[0]


def test_miniswe_keeps_exit_failure_and_reports_upstream_failure():
    data = {"info": {"resolved": False, "config": {"model": {"model_name": "unit-model"}, "environment": {"cwd": "/testbed"}}},
            "messages": [{"role": "assistant", "content": "inspect", "tool_calls": [
                {"id": "call1", "function": "bash", "arguments": {"command": "false"}}]},
                {"role": "tool", "tool_call_id": "call1", "content": "<returncode>1</returncode>"}]}
    steps, metadata = parse_miniswe(json.dumps(data).encode())
    assert steps[0]["expected_exit_code"] == 1
    assert metadata["upstream_passed"] is False


def test_repeated_printed_command_is_only_one_execution():
    raw = b'''=== Ai Message ===
Action: <command>cmake .</command>
Action: <command>cmake .</command>
-- <step_cost> output tokens: 20 </step_cost>
=== Human Message ===
Observation:
exit code: 1
=== Ai Message ===
Action: <command>make</command>
-- <step_cost> output tokens: 10 </step_cost>
=== Human Message ===
Observation:
exit code: 0
'''
    steps, _ = parse_repolauch(raw)
    assert [s["command"] for s in steps] == ["cmake .", "make"]
    assert [s["expected_exit_code"] for s in steps] == [1, 0]


@pytest.mark.parametrize("agent,command,accepted", [
    ("mini-swe-agent", "printf 'hello'", True),
    ("mini-swe-agent", "$31", False),
    ("claude-code", "printf 'hello'", False),
])
def test_condensed_parquet_rejects_missing_tool_inputs(tmp_path, agent, command, accepted):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from parsers import parse_file
    steps = [{"src": "agent", "msg": "run a command", "tools": [{"fn": "bash_command", "cmd": command}], "obs": ""}]
    row = dict(task_name="unit-fixture", model="unit-model", agent=agent, trial_id="unit-trial",
               steps=json.dumps(steps), reward=0)
    path = tmp_path / "fixture.parquet"
    pq.write_table(pa.Table.from_pylist([row]), path)
    if accepted:
        actions, metadata = parse_file(path, "parquet_yoon_v1@0")
        assert actions[0]["command"] == command
        assert metadata["task_id"] == "unit-fixture"
        assert metadata["upstream_passed"] is False
    else:
        with pytest.raises(ValueError):
            parse_file(path, "parquet_yoon_v1@0")
