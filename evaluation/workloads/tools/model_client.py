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
    "epcc": ("https://llm-epcc.com/v1/responses", "EPCC_API_KEY"),
}
DEFAULT_PROFILE = ROOT / "profiles/v2/deepseek.json"


def completion_reservation(cfg):
    """Reserve the documented server default without sending a client limit."""
    if cfg["max_completion_tokens"] is not None:
        return cfg["max_completion_tokens"]
    if cfg["provider"] == "epcc":
        # Conservative reservation based on the local gpt-6.2-sol catalog window.
        # No reply limit is sent. Unused reservations are released on receipt.
        return 500000
    # https://api-docs.deepseek.com/api/create-chat-completion/ (max_tokens)
    if cfg["thinking"] == "disabled":
        return 8192
    return 131072 if cfg["reasoning_effort"] == "max" else 65536


def provider_config(profile=DEFAULT_PROFILE):
    config = read_json(profile) if isinstance(profile, (str, os.PathLike)) else copy.deepcopy(profile)
    provider = config["provider"]
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    allowed = {"provider", "model", "reasoning_effort", "pricing_version", "pricing_per_million",
               "max_completion_tokens", "max_context_tokens", "api_timeout_sec", "max_retries",
               "response_model"}
    if provider == "epcc":
        config.setdefault("max_completion_tokens", None)
        allowed.add("retry_unanswered")
        if type(config.get("retry_unanswered", False)) is not bool:
            raise ValueError("invalid retry_unanswered")
    if provider == "deepseek":
        allowed.add("thinking")
        config.setdefault("max_completion_tokens", None)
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
    config.setdefault("max_context_tokens", None)
    for key in ("max_completion_tokens", "max_context_tokens", "api_timeout_sec", "max_retries"):
        if key == "max_context_tokens" and config[key] is None:
            continue
        if key == "max_completion_tokens" and provider in ("deepseek", "epcc") and config[key] is None:
            continue
        if type(config.get(key)) is not int or config[key] < (0 if key == "max_retries" else 1):
            raise ValueError("invalid " + key)
    rates = config["pricing_per_million"]
    if set(rates) != {"cache_hit", "cache_miss", "output"} or not all(
            type(r) in (float, int) and math.isfinite(r) and r >= 0 for r in rates.values()):
        raise ValueError("a versioned price table is required")
    assert_no_secrets(config)
    return config


def initial_messages(prompt, inputs=(), *, repo_guidance=False, guide=None, opening=()):
    system = (DEFAULT_SYSTEM_PROMPT + " Internet access is disabled."
              " Use a subshell for exit, exec or set -e/-u so the tool session survives."
              " Use shell variables or PID files for background jobs.")
    if inputs:
        system += " Read-only local inputs: " + ", ".join(i["destination"] for i in inputs) + "."
    if repo_guidance:
        system += (
            " You start in the repository at the pinned base commit. Search this checkout for source and tests."
            " Avoid looking for alternate implementations in Git history, package caches or other installations."
            " Reproduce the issue and fix its underlying cause. Check the resulting behavior and related edge"
            " cases, including whether existing tests encode the old behavior."
        )
    if guide and guide.get("mode") == "history":
        system += (" " + guide["guidance"] +
                   " Keep setup and diagnostics reproducible. Use separate turns for distinct checks,"
                   " with one concise bash invocation per turn. Prefer sorted names and sizes, not"
                   " long listings, timestamps, PIDs, elapsed times or random paths. Inspect results"
                   " before editing. Do not combine initial exploration with writing a solution.")
        if opening:
            system += ("\nIn this fresh VM, begin with the following reusable exploration steps."
                       " Each JSON array is one turn. Issue its bash command(s) verbatim in order,"
                       " decoding JSON escapes, then read your own results. If inappropriate or a step"
                       " fails, adapt immediately. After the last step solve and verify independently.\n"
                       + "\n".join(json.dumps(turn, ensure_ascii=False) for turn in opening))
    elif guide and guide.get("mode") == "stage":
        system += (" " + guide["guidance"] +
                   " Choose your own commands. Work in short, distinct stages and inspect results between them."
                   " Keep output reproducible and avoid reporting timings, progress bars and random paths.")
    elif guide:
        system += (" " + guide["guidance"] + "\nFor reproducible setup, begin with these exact bash commands,"
                   " one per turn in order. Copy each line verbatim with no other tool calls in its turn."
                   " After these calls, proceed independently.\n" + "\n".join(guide["prefix"]))
    return [dict(role="system", content=system), dict(role="user", content=prompt)]


def body(messages, cfg):
    if cfg["provider"] == "deepseek":
        return request_body(messages, cfg)
    payload = {"model": cfg["model"], "input": messages, "store": False, "stream": False,
               "reasoning": {"effort": cfg["reasoning_effort"]}, "include": ["reasoning.encrypted_content"],
               "tools": [{"type": "function", **BASH_TOOL["function"], "strict": True}]}
    if cfg["max_completion_tokens"] is not None:
        payload["max_output_tokens"] = cfg["max_completion_tokens"]
    return payload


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
        if finish == "length" and isinstance(calls, list):
            # A billed reply can end mid-argument. Discard the entire batch,
            # including any complete calls before the truncated one.
            calls = []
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
    if provider in ("openai", "epcc"):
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
        # Include outstanding reservations until a receipt settles or releases them.
        self.tokens = self.cost = self.active = self.peak = 0
        self.fingerprint = None
        self.indeterminate = False
        self.halted = False

    def enable_online(self, *, http_pool=None):
        key = os.environ.get(self.key_variable, "").strip()
        if not key or any(c.isspace() for c in key):
            raise ValueError("missing or invalid provider credential")
        self.key = key

        async def post(payload):
            from functools import partial
            send = partial(requests.post, self.endpoint, json=payload,
                headers={"Authorization": "Bearer " + key}, timeout=self.cfg["api_timeout_sec"],
                allow_redirects=False)
            if http_pool is not None:
                return await asyncio.get_running_loop().run_in_executor(http_pool, send)
            return await asyncio.to_thread(send)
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
        generated = completion_reservation(self.cfg)
        log["completion_reserved_tokens"] = generated
        total = prompt + generated
        reserved_cost = max(self.price(prompt, generated), self.price(prompt, generated, prompt))
        if self.cfg["max_context_tokens"] is not None and total > self.cfg["max_context_tokens"]:
            log["admission"] = dict(limit="max_context_tokens", requested=total,
                                    remaining=self.cfg["max_context_tokens"])
            return finish("context_limit")

        def release():
            self.tokens -= total
            self.cost -= reserved_cost

        def uncertain(reason):
            self.indeterminate = True
            log["request_budget"] = dict(requested_tokens=total, requested_cost_usd=reserved_cost)
            return finish(reason)

        queued = now()
        async with self.slots:
            log["slot_ns"] = now()
            log["queue_ns"] = log["slot_ns"] - queued
            if self.halted or self.indeterminate:
                return finish("provider_halted")
            for limit, used, requested in (("max_total_tokens", self.tokens, total),
                                           ("max_cost_usd", self.cost, reserved_cost)):
                if self.budgets[limit] is not None and used + requested > self.budgets[limit]:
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
                    except asyncio.CancelledError as exc:
                        # Dispatch began, but no HTTP receipt reached the coroutine.
                        # Neither cancellation nor an open reservation proves billing.
                        self.indeterminate = True
                        exc.attempt_number = index + 1
                        exc.request_budget = dict(requested_tokens=total, requested_cost_usd=reserved_cost)
                        raise
                    except (requests.RequestException, TimeoutError) as exc:
                        # Never log exception text, request bodies or headers.
                        attempt.update(end_ns=now(), status="indeterminate", error_type=type(exc).__name__)
                    else:
                        attempt.update(end_ns=now(), status=response.status_code)
                    status = attempt["status"]
                    if status == 200:
                        break
                    # EPCC uses stateless requests. Retry only before any reply
                    # has been accepted, never a tool. Billing may be unknown.
                    if status == "indeterminate" or (500 <= status < 600 and status != 503):
                        attempt["usage_unknown"] = True
                        if (not self.cfg.get("retry_unanswered") or status not in ("indeterminate", 500, 502, 504)
                                or index == self.cfg["max_retries"] or self.budgets["max_total_tokens"] is not None
                                or self.budgets["max_cost_usd"] is not None):
                            return uncertain("indeterminate")
                    elif status not in (429, 503) or index == self.cfg["max_retries"]:
                        release()
                        return finish("provider_failure")
                    if not (self.halted or self.indeterminate):
                        attempt["backoff_start_ns"] = now()
                        try:
                            await self.sleep(min(30, 2**index))
                        except asyncio.CancelledError:
                            release()
                            raise
                        attempt["backoff_end_ns"] = now()
                        log["backoff_ns"] += attempt["backoff_end_ns"] - attempt["backoff_start_ns"]
                    if self.halted or self.indeterminate:
                        # This attempt was rejected. Keep the other caller's
                        # reservation and never send this retry after a halt.
                        release()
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
                    if ((self.budgets["max_total_tokens"] is not None and consumed > total) or
                            (self.budgets["max_cost_usd"] is not None and cost > reserved_cost)):
                        self.indeterminate = True
                        return finish("usage_exceeded_reservation")
                    return finish(reason, items, calls)
                except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                    log["protocol_error"] = stage
                    return uncertain("provider_protocol_error")
            finally:
                self.active -= 1
