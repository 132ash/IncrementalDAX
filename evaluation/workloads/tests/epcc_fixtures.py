"""Synthetic HTTP receipts for the test suite and isolated VM fault fixture."""
from itertools import count
import json
from types import SimpleNamespace

import requests

from evaluation.workloads.common.sampling import agent_provider as epcc, flash


def response(status=200, data=None, after=None):
    return SimpleNamespace(status_code=status, json=lambda: data, headers=(
        {} if after is None else {"Retry-After": str(after)}))


def reply(index, action="submit", command=None):
    return dict(model=epcc.BRANCH_RESPONSE, id=f"fixture-{index}",
                choices=[dict(finish_reason="stop", message=dict(role="assistant", reasoning_content="hidden fixture",
                              content=json.dumps(dict(action=action, command=command))))],
                usage=dict(prompt_tokens=120000, completion_tokens=10000, prompt_cache_hit_tokens=100,
                           prompt_cache_miss_tokens=119900, total_tokens=130000,
                           completion_tokens_details=dict(reasoning_tokens=9800)))


def answer(text="inspect\npwd", **changes):
    data = dict(model=epcc.DEFAULT_MODEL, id="test", status="completed",
                output=[dict(type="message", role="assistant", content=[dict(type="output_text", text=text)])],
                usage=dict(input_tokens=20, output_tokens=10, total_tokens=30))
    return response(data=data | changes)


def catalog():
    return response(data=dict(success=True, group_ratio={"default": 1}, data=[dict(
        model_name=epcc.BRANCH_MODEL, enable_groups=["default"], billing_mode="tiered_expr",
        billing_expr=epcc.BRANCH_PRICING[epcc.BRANCH_MODEL])]))


def scripted_http(monkeypatch, replies):
    sent = []
    def request(session, method, url, **kw):
        if method == "GET":
            return catalog()
        assert method == "POST" and len(sent) < len(replies)
        sent.append(kw["json"])
        return replies[len(sent)-1]
    monkeypatch.setattr(requests.Session, "request", request)
    return sent


def native_reply(index, action="submit", command=None, *, make_reply=reply):
    data = make_reply(index, action, command)
    choice, = data["choices"]
    message = choice["message"]
    choice["finish_reason"] = "tool_calls"
    function = dict(name="shell_decision", arguments=message["content"])
    message.update(content=None, tool_calls=[dict(type="function", id=f"call-{index}", function=function)])
    return data


def mock_epcc(monkeypatch, choose, *, make_reply=reply, native=False):
    serial = count()
    def transport(session, method, url, **kw):
        assert not kw["allow_redirects"]
        if method == "GET":
            return catalog()
        assert method == "POST" and url.endswith("/chat/completions")
        body = kw["json"]
        assert body["model"] == "deepseek-v4-flash" and body["reasoning_effort"] == "high"
        assert body["thinking"] == {"type": "enabled"}
        if native:
            system, user = body["messages"]
            assert system == dict(role="system", content=flash.NATIVE_SYSTEM) and user["role"] == "user"
            assert "response_format" not in body and body["tool_choice"] == "auto"
            function, = body["tools"]
            assert function["type"] == "function" and function["function"]["name"] == "shell_decision"
            query = user["content"]
            assert "hidden fixture" not in query
            args = ("inspect", "pwd") if query == flash.NATIVE_PROBE else choose(json.loads(query))
            return response(data=native_reply(next(serial), *args, make_reply=make_reply))
        assert body["response_format"] == flash.action_format()
        assert set(body) == {"model", "messages", "thinking", "reasoning_effort", "response_format", "stream"}
        wire = body["messages"][-1]["content"]
        suffix = flash.OUTPUT + "\n" + flash.TURN
        assert wire.endswith(suffix) and "one JSON object" in suffix
        text = wire.removesuffix(suffix)
        assert "remaining_decisions" not in text and "hidden fixture" not in text
        if text == flash.PROBE:
            return response(data=make_reply(next(serial), "inspect", "pwd"))
        exchanges = body["messages"][1:]
        assert [m["role"] for m in exchanges] == ["user"] + ["assistant", "user"] * (len(exchanges) // 2)
        assert all(set(m) == {"role", "content"} for m in exchanges)
        history = []
        for cmd, feedback in zip(exchanges[1::2], exchanges[2::2], strict=True):
            action = json.loads(cmd["content"])
            result = json.loads(feedback["content"].splitlines()[0])["result"]
            history.append(dict(role=action["action"], command=action["command"], result=result))
        return response(data=make_reply(next(serial), *choose(dict(json.loads(text.splitlines()[-1]), history=history))))
    monkeypatch.setattr(requests.Session, "request", transport)
