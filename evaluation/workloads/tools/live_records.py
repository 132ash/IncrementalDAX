"""Deterministic conversion of live response/execution journals into v1 actions."""
from __future__ import annotations

import base64
import copy
import json
import os
from pathlib import Path
from datetime import datetime

from common import sha256
from deepseek_client import assert_no_secrets, estimate_cost, exact_usage, pricing_tier
from live_config import digest_json


def observation(result, limit):
    """A strict UTF-8 byte limit across stdout, stderr and metadata, with head/tail."""
    stdout = base64.b64decode(result["stdout_b64"]).decode("utf-8", "replace")
    stderr = base64.b64decode(result["stderr_b64"]).decode("utf-8", "replace")
    raw = (f'exit_code={result["exit_code"]}\nstdout:\n{stdout}\nstderr:\n{stderr}').encode()
    if len(raw) <= limit:
        return raw.decode()
    marker = b"\n...[truncated]...\n"
    if limit <= len(marker):
        return marker[:limit].decode("utf-8", "ignore")
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return raw[:head].decode("utf-8", "ignore") + marker.decode() + raw[-tail:].decode("utf-8", "ignore")


def atomic_raw(path, value):
    """Large, ignored journals are atomic and durable; published files use size gates."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def tool_commands(response):
    message = response["choices"][0]["message"]
    if message.get("role") != "assistant":
        raise ValueError("expected an assistant message")
    calls = message.get("tool_calls") or []
    ids, commands = set(), []
    for call in calls:
        if call.get("type") != "function" or call["function"]["name"] != "bash":
            raise ValueError("only the bash tool is allowed")
        args = json.loads(call["function"]["arguments"])
        if set(args) != {"command"} or not isinstance(args["command"], str) or "\x00" in args["command"]:
            raise ValueError("bash requires exactly one string command")
        if call["id"] in ids:
            raise ValueError("duplicate tool call ID")
        ids.add(call["id"])
        assert_no_secrets(args)
        commands.append(args["command"])
    return commands


def normalized_bytes(steps):
    return "".join(json.dumps(s, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n" for s in steps).encode()


def parse_live_raw(raw):
    contract, config = raw["contract"], raw["config"]
    messages = [{"role": "system", "content": contract["system_prompt"]},
                {"role": "user", "content": contract["task_prompt"]}]
    steps, timings = [], []
    for ti, turn in enumerate(raw["turns"]):
        if turn.get("redacted"):
            raise ValueError("sensitive API response was redacted; altered commands cannot be admitted")
        if turn["request_messages_sha256"] != digest_json(messages):
            raise ValueError("raw request history / prompt was modified")
        usage = exact_usage(turn["response"])
        if usage != turn["usage"]:
            raise ValueError("raw usage differs from API response")
        tier = pricing_tier(datetime.fromisoformat(turn["requested_at"]), config.get("off_peak_dates", []))
        if tier != turn["pricing_tier"] or abs(estimate_cost(usage, config["model"], tier,
                config.get("pricing_per_million")) - turn["estimated_cost_usd"]) > 1e-12:
            raise ValueError("raw pricing tier or cost differs from the frozen pricing policy")
        commands = tool_commands(turn["response"])
        message = turn["response"]["choices"][0]["message"]
        messages.append(copy.deepcopy(message))
        if len(turn["executions"]) > len(commands):
            raise ValueError("more execution records than model tool calls")
        for ci, result in enumerate(turn["executions"]):
            for stream in ("stdout", "stderr"):
                content = base64.b64decode(result[stream + "_b64"], validate=True)
                if len(content) != result[stream + "_bytes"] or sha256(content) != result[stream + "_sha256"]:
                    raise ValueError("raw command output hash or length differs")
            if not result["cwd"].startswith("/") or type(result["exit_code"]) is not int:
                raise ValueError("execution needs an absolute cwd and exact exit code")
            sid = len(steps) + 1
            first = ci == 0
            steps.append(dict(step_id=sid, tool="bash", command=commands[ci], cwd=result["cwd"],
                expected_exit_code=result["exit_code"], output_tokens=usage["completion_tokens"] if first else 0,
                token_source="exact", token_basis="assistant_turn_once" if first else "shared_turn_already_counted",
                source_turn_index=ti, source_locator=f"turn:{ti}/call:{ci}", execution={"mode": "persistent_bash"}))
            timings.append(dict(step_id=sid, api_latency_ms=turn["api_latency_ms"] if first else 0,
                exec_latency_ms=result["exec_latency_ms"],
                **{k: (v if first or v is None else 0) for k, v in usage.items()},
                pricing_tier=turn["pricing_tier"], estimated_cost_usd=turn["estimated_cost_usd"] if first else 0,
                stdout_bytes=result["stdout_bytes"], stderr_bytes=result["stderr_bytes"],
                workspace_dirty_files_hint=result.get("workspace_dirty_files_hint")))
            messages.append({"role": "tool", "tool_call_id": message["tool_calls"][ci]["id"],
                             "content": observation(result, config["max_tool_output_bytes"])})
        if len(turn["executions"]) < len(commands) and ti != len(raw["turns"]) - 1:
            raise ValueError("new API request before all pending tool calls were executed")
    if raw["messages"] != messages:
        raise ValueError("raw conversation history cannot be reproduced")
    sidecar = {"schema_version": "1.0", "task_id": contract["task_id"], "campaign_id": raw["campaign_id"],
               "rollout_id": raw["rollout_id"], "steps": timings}
    return steps, sidecar


def owned_usage(records):
    turns = [t for raw in records for t in raw["turns"] if t["owner_rollout_id"] == raw["rollout_id"]]
    return {"api_requests": len(turns), "total_tokens": sum(t["usage"]["prompt_tokens"] + t["usage"]["completion_tokens"] for t in turns),
            "estimated_cost_usd": sum(t["estimated_cost_usd"] for t in turns),
            "prompt_tokens": sum(t["usage"]["prompt_tokens"] for t in turns),
            "completion_tokens": sum(t["usage"]["completion_tokens"] for t in turns),
            **{key: sum(t["usage"][key] for t in turns) if all(t["usage"][key] is not None for t in turns) else None
               for key in ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens")}}
