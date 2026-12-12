"""Host-only, non-streaming provider adapters for the v2 collector."""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
from dataclasses import dataclass

import requests

from common import ROOT, read_json
from deepseek_client import BASH_TOOL, DEFAULT_SYSTEM_PROMPT, assert_no_secrets, exact_usage, request_body
from evaluation.rollout.events import canonical, identity

PROVIDERS = {
    "deepseek": ("https://api.deepseek.com/v1/chat/completions", "DEEPSEEK_API_KEY"),
    "openai": ("https://api.openai.com/v1/responses", "OPENAI_API_KEY"),
}
DEFAULT_PROFILE = ROOT / "profiles/v2/deepseek.json"
OUTPUT_GUIDANCE = {
    "reproducible-v1": (
        "Keep Bash output concise and reproducible while preserving failures and meaningful results. "
        "For directory inspection, show sorted names, counts or small deterministic samples. "
        "Avoid long listings, raw process or socket tables, PIDs, timestamps, timings and progress bars. "
        "Avoid pipelines that close early and cause broken pipes. For readiness checks, use bounded "
        "retries and report the final functional result. Keep background logs separate from tool output. "
        "Run the required checks on the full inputs and report errors accurately."
    ),
}


def provider_config(profile=DEFAULT_PROFILE):
    config = read_json(profile) if isinstance(profile, (str, os.PathLike)) else copy.deepcopy(profile)
    provider = config["provider"]
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    allowed = {"provider", "model", "reasoning_effort", "pricing_version", "pricing_per_million",
               "max_completion_tokens", "max_context_tokens", "api_timeout_sec", "max_retries",
               "response_model"}
    if provider == "deepseek":
        allowed.add("thinking")
        if config.get("thinking") not in ("enabled", "disabled"):
            raise ValueError("invalid thinking mode")
    if set(config) - allowed:
        raise ValueError("unsupported provider options")
    for name in ("model", "pricing_version", "response_model"):
        value = config.get(name, config["model"] if name == "response_model" else "")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("missing " + name)
    if config.get("reasoning_effort") not in ("low", "medium", "high", "max", "xhigh"):
        raise ValueError("invalid reasoning_effort")
    for key in ("max_completion_tokens", "max_context_tokens", "api_timeout_sec", "max_retries"):
        if type(config[key]) is not int or config[key] < (0 if key == "max_retries" else 1):
            raise ValueError("invalid " + key)
    rates = config["pricing_per_million"]
    if set(rates) != {"cache_hit", "cache_miss", "output"} or not all(
            type(r) in (float, int) and math.isfinite(r) and r >= 0 for r in rates.values()):
        raise ValueError("a versioned price table is required")
    assert_no_secrets(config)
    return config


def initial_messages(prompt, inputs=(), *, output_guidance=None):
    system = DEFAULT_SYSTEM_PROMPT + " Internet access is disabled."
    if inputs:
        system += " Read-only local inputs: " + ", ".join(i["destination"] for i in inputs) + "."
    if output_guidance is not None:
        system += " " + OUTPUT_GUIDANCE[output_guidance]
    return [dict(role="system", content=system), dict(role="user", content=prompt)]


def body(messages, cfg):
    if cfg["provider"] == "deepseek":
        return request_body(messages, cfg)
    return {"model": cfg["model"], "input": messages, "store": False, "stream": False,
            "reasoning": {"effort": cfg["reasoning_effort"]}, "include": ["reasoning.encrypted_content"],
            "max_output_tokens": cfg["max_completion_tokens"],
            "tools": [{"type": "function", **BASH_TOOL["function"], "strict": True}]}


def parse_payload(data, cfg):
    if data.get("model") != cfg.get("response_model", cfg["model"]):
        raise ValueError("provider response model differs")
    if cfg["provider"] == "deepseek":
        if len(data["choices"]) != 1:
            raise ValueError("expected exactly one reply")
        choice = data["choices"][0]
        msg = choice["message"]
        if msg.get("role") != "assistant":
            raise ValueError("expected assistant")
        items = [msg]
        calls = msg.get("tool_calls") or []
        finish = choice["finish_reason"]
        if finish == "tool_calls" and not calls or calls and finish != "tool_calls":
            raise ValueError("incomplete tool reply")
        if calls and cfg["thinking"] == "enabled" and not isinstance(msg.get("reasoning_content"), str):
            raise ValueError("incomplete thinking state")
        usage = exact_usage(data)
    else:
        items = data["output"]
        if not items or any(item["type"] not in ("message", "reasoning", "function_call") for item in items):
            raise ValueError("unexpected Responses output")
        if any(i["type"] == "reasoning" and not i.get("encrypted_content") for i in items):
            raise ValueError("encrypted state missing")
        if data["status"] not in ("completed", "incomplete"):
            raise ValueError("failed response")
        finish = "stop" if data["status"] == "completed" else "length"
        calls = [dict(id=i["call_id"], type="function", function=i) for i in items if i["type"] == "function_call"]
        if calls and finish == "stop":
            finish = "tool_calls"
        elif calls:
            raise ValueError("incomplete tool reply")
        u = data["usage"]
        cached = (u.get("input_tokens_details") or {}).get("cached_tokens")
        usage = exact_usage({"usage": dict(prompt_tokens=u["input_tokens"], completion_tokens=u["output_tokens"],
            completion_tokens_details=u.get("output_tokens_details"), prompt_cache_hit_tokens=cached,
            prompt_cache_miss_tokens=u["input_tokens"] - cached if cached is not None else None)})
    actions, seen = [], set()
    for call in calls:
        function = call["function"]
        if call.get("type") != "function" or function["name"] != "bash":
            raise ValueError("only bash is supported")
        args = json.loads(function["arguments"])
        cid = call["id"]
        if not isinstance(cid, str) or not cid or cid in seen or not isinstance(args, dict) or \
                set(args) != {"command"} or not isinstance(args["command"], str) or "\0" in args["command"]:
            raise ValueError("invalid tool call")
        assert_no_secrets([cid, args])
        actions.append((cid, args["command"]))
        seen.add(cid)
    return items, actions, finish, usage


def tool_result(provider, cid, content):
    if provider == "openai":
        return dict(type="function_call_output", call_id=cid, output=content)
    return dict(role="tool", tool_call_id=cid, content=content)


@dataclass
class Decision:
    metadata: dict
    items: list
    calls: list


class Provider:
    """One event loop owns the budget. No await between checking and reserving."""
    def __init__(self, config, budgets, *, transport=None, sleep=asyncio.sleep):
        self.cfg = provider_config(config)
        self.endpoint, self.key_variable = PROVIDERS[self.cfg["provider"]]
        self.key = None
        self.transport = transport
        self.sleep = sleep
        self.budgets = budgets
        self.slots = asyncio.Semaphore(budgets["max_inflight_requests"])
        self.tokens = self.cost = self.active = self.peak = 0
        self.fingerprint = None
        self.indeterminate = False

    def enable_online(self):
        key = os.environ.get(self.key_variable, "").strip()
        if not key or any(c.isspace() for c in key):
            raise ValueError("missing or invalid provider credential")
        self.key = key

        async def post(payload):
            return await asyncio.to_thread(requests.post, self.endpoint, json=payload,
                headers={"Authorization": "Bearer " + key}, timeout=self.cfg["api_timeout_sec"],
                allow_redirects=False)
        self.transport = post

    def price(self, prompt, generated, hits=0):
        rates = self.cfg["pricing_per_million"]
        return (hits * rates["cache_hit"] + (prompt - hits) * rates["cache_miss"] +
                generated * rates["output"]) / 1e6

    async def decide(self, messages, request_id, now):
        if self.transport is None:
            raise RuntimeError("online sampling is disabled")
        ready = now()
        log = dict(ready_ns=ready, attempts=[], request_id=request_id, queue_ns=0, backoff_ns=0,
                   usage=None, estimated_cost_usd=None, call_ids=[])
        def finish(reason, items=None, calls=None):
            end = now()
            log.update(finish_reason=reason, observed_wait_ns=end - ready, decision_ns=end,
                       call_ids=[c for c, _ in calls or []])
            return Decision(log, items or [], calls or [])
        payload = body(messages, self.cfg)
        # Use the serialized byte count plus framing allowance as a conservative
        # prompt reservation. Never discount cache hits until usage arrives.
        prompt = len(canonical(payload)) + 128 + 16 * len(messages)
        generated = self.cfg["max_completion_tokens"]
        total = prompt + generated
        reserved_cost = max(self.price(prompt, generated), self.price(prompt, generated, prompt))
        if total > self.cfg["max_context_tokens"]:
            log["admission"] = dict(limit="max_context_tokens", requested=total,
                                    remaining=self.cfg["max_context_tokens"])
            return finish("context_limit")
        queued = now()
        async with self.slots:
            log.update(slot_ns=now(), queue_ns=0)
            log["queue_ns"] = log["slot_ns"] - queued
            if self.indeterminate:
                return finish("provider_halted")
            for limit, used, requested in (("max_total_tokens", self.tokens, total),
                                           ("max_cost_usd", self.cost, reserved_cost)):
                if used + requested > self.budgets[limit]:
                    log["admission"] = dict(limit=limit, requested=requested,
                                            remaining=self.budgets[limit] - used)
                    return finish("budget_exhausted")
            self.tokens += total
            self.cost += reserved_cost
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                for index in range(self.cfg["max_retries"] + 1):
                    attempt = dict(start_ns=now(), first_token_ns=None)
                    log["attempts"].append(attempt)
                    try:
                        response = await self.transport(payload)
                    except (requests.RequestException, TimeoutError):
                        attempt.update(end_ns=now(), status="indeterminate")
                        self.indeterminate = True
                        return finish("indeterminate")
                    attempt.update(end_ns=now(), status=response.status_code)
                    if response.status_code == 200:
                        break
                    # A gateway or upstream error may follow an already billed
                    # completion. Only 503 is a registered retryable server rejection.
                    if 500 <= response.status_code < 600 and response.status_code != 503:
                        self.indeterminate = True
                        return finish("indeterminate")
                    if response.status_code not in (429, 503) or index == self.cfg["max_retries"]:
                        self.tokens -= total
                        self.cost -= reserved_cost
                        return finish("provider_failure")
                    attempt["backoff_start_ns"] = now()
                    await self.sleep(min(30, 2**index))
                    attempt["backoff_end_ns"] = now()
                    log["backoff_ns"] += attempt["backoff_end_ns"] - attempt["backoff_start_ns"]
                    if self.indeterminate:
                        # This attempt was rejected. Keep the other caller's
                        # reservation and never send this retry after a halt.
                        self.tokens -= total
                        self.cost -= reserved_cost
                        return finish("provider_halted")
                stage = "invalid_json"
                try:
                    data = response.json()
                    stage = "credential_echo"
                    if self.key and self.key in json.dumps(data):
                        raise ValueError("credential echo")
                    stage = "model_mismatch" if data.get("model") != self.cfg.get(
                        "response_model", self.cfg["model"]) else "invalid_reply"
                    items, calls, reason, usage = parse_payload(data, self.cfg)
                    stage = "fingerprint_drift"
                    version = data.get("system_fingerprint") or "unknown"
                    if self.fingerprint is not None and version != self.fingerprint:
                        raise ValueError("service fingerprint changed during batch")
                    self.fingerprint = version
                    stage = "invalid_metadata"
                    request = data.get("id")
                    assert_no_secrets([request, version])
                    cost = self.price(usage["prompt_tokens"], usage["completion_tokens"],
                                      usage["prompt_cache_hit_tokens"] or 0)
                    log.update(usage=usage, estimated_cost_usd=cost, model=data["model"],
                               model_fingerprint=version, provider_request_id=request,
                               response_id=identity(items))
                    consumed = usage["prompt_tokens"] + usage["completion_tokens"]
                    self.tokens += consumed - total
                    self.cost += cost - reserved_cost
                    if consumed > total or cost > reserved_cost:
                        self.indeterminate = True
                        return finish("usage_exceeded_reservation")
                    return finish(reason, items, calls)
                except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                    self.indeterminate = True
                    log["protocol_error"] = stage
                    return finish("provider_protocol_error")
            finally:
                self.active -= 1
