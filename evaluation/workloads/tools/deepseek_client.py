"""DeepSeek tool-calling transport, exact usage accounting and credential hygiene.

Prices checked against https://api-docs.deepseek.com/quick_start/pricing/
on 2026-12-10. Holiday discounts can be supplied explicitly; otherwise the
weekday schedule is a conservative estimate, never a billing receipt.
"""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

from common import REPO, ROOT

BASH_TOOL = {"type": "function", "function": {
    "name": "bash", "description": "Execute a command in the task VM's persistent Bash environment.",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                   "required": ["command"], "additionalProperties": False}}}
DEFAULT_SYSTEM_PROMPT = (
    "Complete the user's task in the provided VM. Use only the bash tool. "
    "The shell preserves its working directory and variables between commands. "
    "Tool output may be truncated. Inspect and verify your work. "
    "When finished, respond with a concise final answer without tool calls."
)
PRICES = {"deepseek-flash": {"cache_hit": .006, "cache_miss": .30, "output": 1.20},
          "deepseek-v4-pro": {"cache_hit": .044, "cache_miss": 1.32, "output": 3.96}}
SENSITIVE = re.compile(r"(?<![A-Za-z0-9])sk-|Bearer\s|api_key|DEEPSEEK_API_KEY|OPENAI_API_KEY", re.I)


class SamplingPaused(RuntimeError):
    """A recoverable stop; the engine saves its state before releasing resources."""


class BudgetExceeded(SamplingPaused):
    pass


def assert_no_secrets(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if SENSITIVE.search(text):
        raise ValueError("sensitive credential pattern in live sampling artifact")


def redact(value, secret=None):
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if k.lower() in {"authorization", "api_key"} else redact(v, secret))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secret) for v in value]
    if isinstance(value, str):
        if secret:
            value = value.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)Bearer\s+\S+|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]+", "[REDACTED]", value)
    return value


def endpoint_uri(value):
    uri = urlsplit(value)
    if uri.scheme != "https" or not uri.hostname or uri.username or uri.password or uri.query or uri.fragment:
        raise ValueError("API endpoint must be an HTTPS URI without credentials, query or fragment")
    return urlunsplit((uri.scheme, uri.netloc, uri.path.rstrip("/"), "", ""))


def read_key_file(path):
    path = Path(path).absolute()
    # Check both the spelling and resolved target (including symlinks) before reading.
    for candidate in {path, path.resolve()}:
        result = subprocess.run(["git", "-C", str(candidate.parent), "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True)
        if result.returncode:
            raise ValueError("credential file must be inside a Git repository and ignored")
        repo = Path(result.stdout.strip())
        relative = str(candidate.relative_to(repo))
        tracked = subprocess.run(["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", relative],
                                 capture_output=True)
        if tracked.returncode == 0:
            raise ValueError("refusing to read Git-tracked credential file")
        ignored = subprocess.run(["git", "-C", str(repo), "check-ignore", "--quiet", "--", relative])
        if ignored.returncode:
            raise ValueError("credential file must be Git-ignored")
    key = path.read_text().strip()
    if not key or any(c.isspace() for c in key):
        raise ValueError("credential file must contain exactly one nonempty key")
    return key


def pricing_tier(at=None, holidays=()):
    at = (at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    peak = at.weekday() < 5 and (1 <= at.hour < 4 or 6 <= at.hour < 10)
    return "peak" if peak and at.date().isoformat() not in holidays else "off_peak"


def exact_usage(response):
    usage = response.get("usage", {})
    result = {}
    for key in ("prompt_tokens", "completion_tokens"):
        value = usage.get(key)
        if type(value) is not int or value < 0:
            raise ValueError("API response is missing exact token usage")
        result[key] = value
    for key in ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens"):
        value = usage.get(key)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("invalid cache token usage")
        result[key] = value
    hit, miss = result["prompt_cache_hit_tokens"], result["prompt_cache_miss_tokens"]
    if hit is not None and miss is not None and hit + miss != result["prompt_tokens"]:
        raise ValueError("cache token usage does not sum to prompt tokens")
    reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if reasoning is not None and (type(reasoning) is not int or not 0 <= reasoning <= result["completion_tokens"]):
        raise ValueError("invalid reasoning token usage")
    result["reasoning_tokens"] = reasoning  # Missing metrics remain unknown, never invented zeroes.
    return result


def estimate_cost(usage, model, tier, prices=None):
    rates = prices or PRICES.get(model)
    if rates is None:
        raise ValueError("unknown model pricing; provide pricing_per_million in the profile")
    hit = usage["prompt_cache_hit_tokens"] or 0
    miss = usage["prompt_tokens"] - hit
    return (hit * rates["cache_hit"] + miss * rates["cache_miss"] +
            usage["completion_tokens"] * rates["output"]) / 1_000_000 * (1 if tier == "peak" else .5)


class Budget:
    """Soft cap: already in-flight requests can finish, no new requests after cap."""
    def __init__(self, max_total_tokens=None, max_cost_usd=None, *, tokens=0, cost=0):
        self.max_total_tokens, self.max_cost_usd = max_total_tokens, max_cost_usd
        self.tokens, self.cost = tokens, cost
        self.lock = threading.Lock()

    def check(self):
        with self.lock:
            if ((self.max_total_tokens is not None and self.tokens >= self.max_total_tokens) or
                    (self.max_cost_usd is not None and self.cost >= self.max_cost_usd)):
                raise BudgetExceeded("sampling budget reached; increase the cap with --resume to continue")

    def record(self, usage, cost):
        with self.lock:
            self.tokens += usage["prompt_tokens"] + usage["completion_tokens"]
            self.cost += cost


def request_body(messages, config, temperature=None):
    body = {"model": config["model"], "messages": copy.deepcopy(messages), "tools": [copy.deepcopy(BASH_TOOL)],
            "stream": False, "max_tokens": config["max_completion_tokens"],
            "thinking": {"type": config["thinking"]}}
    if config["thinking"] == "enabled":
        body["reasoning_effort"] = config["reasoning_effort"]
    else:
        if temperature is not None:
            body["temperature"] = temperature
        for key in ("presence_penalty", "frequency_penalty"):
            if key in config:
                body[key] = config[key]
    return body  # extra_body.thinking in SDK terminology is top-level thinking on the wire.


class DeepSeekClient:
    def __init__(self, key, config, budget, *, transport=None, sleep=time.sleep, now=None):
        self._key = key
        self.config, self.budget = config, budget
        if transport is None:
            raise ValueError("v1 HTTP transport is disabled; use live_sample_rollouts.py --online")
        self.transport = transport
        self.sleep, self.now = sleep, now or (lambda: datetime.now(timezone.utc))
        self.endpoint = endpoint_uri(config["api_base"])
        self.semaphore = threading.BoundedSemaphore(config["concurrency"])

    def complete(self, messages, *, temperature=None, rollout_id=None):
        body = request_body(messages, self.config, temperature)
        with self.semaphore:
            for attempt in range(self.config["max_retries"] + 1):
                self.budget.check()
                requested_at = self.now()
                tier = pricing_tier(requested_at, self.config.get("off_peak_dates", []))
                if self.config.get("off_peak_only") and tier == "peak":
                    raise SamplingPaused("peak pricing window; resume during off-peak hours")
                started = time.monotonic()
                try:
                    response = self.transport(self.endpoint + "/chat/completions", json=body,
                        headers={"Authorization": "Bearer " + self._key, "Content-Type": "application/json"},
                        timeout=self.config["api_timeout_sec"], allow_redirects=False)
                    if response.status_code == 429 or 500 <= response.status_code < 600:
                        raise requests.ConnectionError("retryable API status")
                    if response.status_code != 200:
                        raise SamplingPaused(f"DeepSeek HTTP {response.status_code}; response body withheld")
                    payload = response.json()
                    usage = exact_usage(payload)
                    cost = estimate_cost(usage, self.config["model"], tier, self.config.get("pricing_per_million"))
                    self.budget.record(usage, cost)
                    # Do not archive request headers or exception text from the transport.
                    cleaned = redact(payload, self._key)
                    return {"response": cleaned, "redacted": cleaned != payload, "usage": usage,
                            "api_latency_ms": (time.monotonic() - started) * 1000,
                            "pricing_tier": tier, "estimated_cost_usd": cost,
                            "requested_at": requested_at.isoformat()}
                except (requests.RequestException, TimeoutError):
                    if attempt >= self.config["max_retries"]:
                        raise SamplingPaused("DeepSeek request retries exhausted; state saved for resume") from None
                    self.sleep(min(30, 2 ** attempt))
                except (ValueError, KeyError, TypeError):
                    raise SamplingPaused("invalid DeepSeek response; exact usage is required") from None
