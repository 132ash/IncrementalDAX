"""Host-side EPCC decisions, metered across sampling attempts of one graph."""
import asyncio
import fcntl
import json
import math
import os
import time
from functools import partial
from pathlib import Path

from evaluation.workloads.common.sampling.request_queue import HTTP_CONCURRENCY
from evaluation.workloads.runner.events import canonical, identity


class AgentProviderError(RuntimeError):
    """A sanitized sampling error. No credentials, replies or HTTP URLs in exceptions."""


META_KEYS = frozenset("""
model api request_id prompt_tokens completion_tokens cache_hit_tokens cache_write_tokens
cost_usd observed_wait_ns response_sha256 prompt_sha256 provider_request_sha256
""".split())
DEFAULT_MODEL = "gpt-6.1-sol"
FALLBACK = "glm-5.3-flash"
BRANCH_MODEL = "deepseek-v4-flash"
BRANCH_RESPONSE = "deepseek-flash"
MAX_OUTPUT = 1536
SHELL_OUTPUT = 4096
TIMEOUT = 60
# Input, output, cache read, cache creation in USD per million tokens.
# Debit the maximum (daytime) multiplier for Flash, even across a tariff boundary.
RATES = {BRANCH_MODEL: (.30, 1.20, .006, 0.), DEFAULT_MODEL: (.135, .675, .007, .17), "gpt-6.2-sol": (.135, .675, .007, .17),
         "gpt-6-sol": (.135, .675, .0135, .17), FALLBACK: (.15, .5, .03, 0.)}
GPT = 'tier("base", p * 0.135 + c * 0.675 + cr * 0.007 + cc * 0.17)'
PRICING = {
    DEFAULT_MODEL: GPT, "gpt-6.2-sol": GPT,
    "gpt-6-sol": ('len <= 272000 ? tier("standard", p * 0.135 + c * 0.675 + cr * 0.0135 + cc * 0.17)'
                  ' : tier("long_context", p * 0.27 + c * 1.35 + cr * 0.027 + cc * 0.3375)'),
    FALLBACK: 'tier("base", p * 0.15 + c * 0.5 + cr * 0.03)',
}

BRANCH_PRICING = {
    **PRICING,
    BRANCH_MODEL: ('(tier("base", p * 0.15 + c * 0.6 + cr * 0.003)) * '
                   '(hour("Asia/Shanghai") >= 9 && hour("Asia/Shanghai") < 18 ? 2 : 1)'),
}


def branch_config(model):
    """A branch sampler uses one fixed provider model for every path."""
    if model not in (BRANCH_MODEL, DEFAULT_MODEL):
        raise ValueError("unsupported branch model")
    flash = model == BRANCH_MODEL
    config = dict(provider="epcc", model=model, response_model=BRANCH_RESPONSE if flash else model,
                  fallback=None, max_completion_tokens=MAX_OUTPUT,
                  price_id=identity(BRANCH_PRICING if flash else PRICING))
    if flash:
        config.update(max_multiplier=2, thinking="disabled")
    return config


def _price(model, inp, out, hits=0, writes=0):
    p, c, cr, cc = RATES[model]
    return ((inp - hits - writes)*p + out*c + hits*cr + writes*cc)/1e6


def _payload(model, prompt):
    message = dict(role="user", content=prompt)
    if model == BRANCH_MODEL:
        return "chat/completions", dict(model=model, messages=[message], stream=False,
                                        thinking={"type": "disabled"}, max_tokens=MAX_OUTPUT)
    if model == FALLBACK:
        return "chat/completions", dict(model=model, messages=[message], stream=False, max_tokens=MAX_OUTPUT)
    return "responses", dict(model=model, input=[message], store=False, stream=False,
                             reasoning={"effort": "low"}, max_output_tokens=MAX_OUTPUT)


def shell_answer(text):
    """Keep multiline Bash verbatim, without JSON escaping or extracting prose."""
    first, _, command = text.partition("\n")
    if text in ("submit", "adopt"):
        return {text: True}
    if first not in ("inspect", "prepare", "attempt"):
        raise ValueError("invalid shell header")
    if not command.strip() or len(command.encode()) > 16384 or "\x00" in command or "```" in command:
        raise ValueError("invalid shell body")
    return dict(role=first, command=command)


def rejection(response):
    """Classify errors locally. Never persist a provider's free-form text."""
    status = response.status_code
    if status in (401, 403):
        return "authentication"
    if status == 402:
        return "billing"
    try:
        error = str(response.json().get("error", "")).lower()
    except (ValueError, AttributeError):
        error = ""
    if any(s in error for s in ("quota", "balance", "配额", "额度", "余额", "credit")):
        return "quota"
    if any(s in error for s in ("price", "billing", "payment", "计费", "价格")):
        return "billing"
    if any(s in error for s in ("auth", "permission", "invalid_api_key")):
        return "authentication"
    if status == 400 or any(s in error for s in ("invalid_request", "model_not_found", "context_length")):
        return "invalid_request"
    return "rate_limit" if status == 429 else "http_error"


def rejected_request(response):
    """Keep a bounded classification of a 400, never service text, IDs or user data."""
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return {"format": "invalid"}
    if not isinstance(error, dict):
        return {"format": "unstructured"}
    fields = {
        "type": ("invalid_request_error", "server_error", "api_error", "rate_limit_error", "upstream_error"),
        "code": ("invalid_request_error", "context_length_exceeded", "invalid_value", "invalid_type",
                 "unsupported_parameter", "unsupported_value", "model_not_found", "insufficient_quota",
                 "rate_limit_exceeded", "timeout", "content_policy_violation"),
        "param": ("model", "input", "stream", "store", "reasoning", "reasoning.effort", "max_output_tokens",
                  "thinking", "reasoning_effort", "response_format"),
    }
    result = {k: error[k] if error[k] in allowed else ("empty" if error[k] == "" else "other")
              for k, allowed in fields.items() if error.get(k) is not None}
    message = str(error.get("message", "")).lower()
    # Some gateways leave both code and param blank. Never log quoted input
    # or a fragment of the error text, even for a malformed response.
    for label, phrases in (
            ("context", ("context length", "context_length", "too many tokens", "context window")),
            ("parameter", ("invalid parameter", "unsupported parameter", "unknown parameter")),
            ("timeout", ("timed out", "timeout", "超时")),
            ("content", ("content policy", "content filter", "safety policy")),
            ("upstream", ("upstream", "上游")),
            ("encoding", ("invalid json", "invalid utf", "invalid unicode"))):
        if any(s in message for s in phrases):
            result["category"] = label
            break
    return result


def response_shape(data, reason=None):
    """An unverified HTTP 200 may explain a stop, but cannot settle a debit."""
    def tag(item, key, allowed):
        if not isinstance(item, dict):
            return "invalid"
        value = item.get(key)
        return value if value is None or value in allowed else "other"

    if not isinstance(data, dict):
        return {"status": "invalid"}
    statuses = ("completed", "failed", "in_progress", "cancelled", "queued", "incomplete")
    result = dict(status=tag(data, "status", statuses))
    usage = data.get("usage")
    if isinstance(usage, dict):
        for key in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens"):
            if type(usage.get(key)) is int and usage[key] >= 0:
                result[key] = usage[key]
    choices = data.get("choices")
    if isinstance(choices, list):
        result["choice_count"] = len(choices)
        if len(choices) == 1:
            result["finish_reason"] = tag(choices[0], "finish_reason",
                                          ("stop", "length", "content_filter", "tool_calls", "function_call"))
    output = data.get("output")
    if isinstance(output, list):
        kinds = [tag(item, "type", ("reasoning", "message", "function_call")) for item in output]
        result.update(output_types=kinds, message_count=kinds.count("message"), messages=[])
        for item, kind in zip(output, kinds):
            if kind == "message":
                message = dict(phase=tag(item, "phase", ("commentary", "final_answer")),
                               status=tag(item, "status", statuses))
                parts = item.get("content")
                if isinstance(parts, list):
                    message.update(part_count=len(parts), part_types=[
                        tag(part, "type", ("output_text", "refusal")) for part in parts])
                result["messages"].append(message)
        if reason == "invalid shell header" and kinds and "message" in kinds:
            last = next(item for item in reversed(output) if item["type"] == "message")
            text = last["content"][0]["text"]
            header, _, body = text.partition("\n")
            # Distinguish protocol errors without retaining any part of the answer.
            result.update(header_blank=not header.strip(), multiline=bool(body.strip()),
                          fenced=header.lstrip().startswith("```"),
                          padded_action=header.strip() in ("inspect", "prepare", "attempt", "submit", "adopt"))
    return result


def _answer(data, model, *, shell=False, flash_prompt=None, native=False):
    if native and (model != BRANCH_MODEL or flash_prompt is None or shell):
        raise ValueError("unexpected native decision")
    expected = BRANCH_RESPONSE if model == BRANCH_MODEL else model
    if data.get("model") != expected or not isinstance(data.get("id"), str) or not data["id"]:
        raise ValueError("unverified model or request")
    usage = data["usage"]
    if model in (BRANCH_MODEL, FALLBACK):
        choice, = data["choices"]
        if not native and choice["finish_reason"] != "stop":
            raise ValueError("incomplete answer")
        text = choice["message"].get("content") if native else choice["message"]["content"]
        inp, out = usage["prompt_tokens"], usage["completion_tokens"]
        details = usage.get("prompt_tokens_details") or {}
    else:
        if data["status"] != "completed":
            raise ValueError("incomplete answer")
        replies = [item for item in data["output"] if item["type"] == "message"]
        if shell:
            # A Responses turn can include commentary. Only a unique, completed
            # final message may supply a command. Never concatenate alternatives.
            if (not replies or any(item["type"] not in ("reasoning", "message") for item in data["output"])
                    or any(m.get("role", "assistant") != "assistant" or m.get("status", "completed") != "completed"
                           for m in replies)
                    or any(m.get("phase") != "commentary" for m in replies[:-1])
                    or replies[-1].get("phase") not in ((None, "final_answer") if len(replies) == 1
                                                       else ("final_answer",))
                    or len(replies[-1]["content"]) != 1):
                raise ValueError("unexpected message count")
            replies = replies[-1:]
        messages = [part["text"] for item in replies for part in item["content"] if part["type"] == "output_text"]
        if len(messages) != 1:
            raise ValueError("unexpected message count")
        text = messages[0]
        inp, out = usage["input_tokens"], usage["output_tokens"]
        if shell and (usage.get("total_tokens", inp + out) != inp + out
                      or data.get("error") or data.get("incomplete_details")):
            raise ValueError("invalid token receipt")
        details = usage.get("input_tokens_details") or {}
    hits = details.get("cached_tokens", 0)
    if model == BRANCH_MODEL:
        hits = usage.get("prompt_cache_hit_tokens", hits)
        if (details.get("cached_tokens", hits) != hits
                or usage.get("prompt_cache_miss_tokens", inp - hits) + hits != inp):
            raise ValueError("inconsistent cache usage")
    writes = details.get("cache_write_tokens", 0)
    if (any(type(n) is not int or n < 0 for n in (inp, out, hits, writes))
            or hits + writes > inp or not inp or not out or (writes and model in (BRANCH_MODEL, FALLBACK))):
        raise ValueError("invalid token receipt")
    extra = {}
    if flash_prompt is not None:
        from evaluation.workloads.common.sampling.flash import parse
        if not native and not isinstance(text, str):
            raise ValueError("invalid message")
        decision, extra = parse(data, flash_prompt, native=native)
    else:
        if not isinstance(text, str):
            raise ValueError("invalid message")
        text = text.rstrip("\n") if shell else text.strip()
        if not shell and text.startswith("```json\n") and text.endswith("```"):
            text = text[8:-3]
        decision = shell_answer(text) if shell else json.loads(text)
    if not isinstance(decision, dict):
        raise ValueError("expected JSON object")
    return decision, dict(**extra, model=model, prompt_tokens=inp, completion_tokens=out,
                          cache_hit_tokens=hits, cache_write_tokens=writes,
                          cost_usd=_price(model, inp, out, hits, writes),
                          response_sha256=identity(decision), provider_request_sha256=identity(data["id"]))


class AgentProvider:
    """One sampler owns an event loop. The private journal survives retries and crashes."""

    def __init__(self, ledger, graph, *, model=None, branch=False, http_pool=None, prior_usd=0.0,
                 flash_queue=None, key=None, review=None, native=False):
        from evaluation.workloads.common.sampling.model_client import (
            DEFAULT_PROFILE,
            LIMITS,
            Provider,
            assert_no_secrets,
        )
        model = model or DEFAULT_MODEL
        if model not in RATES or not 0 <= prior_usd < LIMITS["max_cost_usd"]:
            raise AgentProviderError("unknown model or invalid initial reservation")
        self.graph, self.ledger = graph, Path(ledger)
        self.ledger.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.http_pool = http_pool
        self.limits = LIMITS
        self.clean = assert_no_secrets
        self.clean(graph)
        self.provider = Provider(DEFAULT_PROFILE, LIMITS)
        self.url = self.provider.endpoint.rsplit("/", 1)[0]
        self.key = (os.environ.pop(self.provider.key_variable, "") if key is None else key).strip()
        if not self.key or any(c.isspace() for c in self.key):
            raise AgentProviderError("missing or invalid EPCC credential")
        self.cfg = dict(provider="epcc", model=model, fallback=FALLBACK,
                        price_id=identity(PRICING), max_completion_tokens=MAX_OUTPUT)
        self.pricing = PRICING
        self.models = list(dict.fromkeys([model, FALLBACK]))
        if branch or model == BRANCH_MODEL:
            self.pricing = BRANCH_PRICING if model == BRANCH_MODEL else PRICING
            self.models = [model]
            self.cfg = branch_config(model)
        self.slots = asyncio.Semaphore(LIMITS["max_inflight_requests"])
        self.lock = asyncio.Lock()
        self.available = None
        self.prior = prior_usd
        self.connections = None
        self.queue = None
        self.review = review
        self.flash = flash_queue is not None
        self.native = native
        if native and not self.flash:
            raise AgentProviderError("native decisions require Flash")
        if self.flash:
            from evaluation.workloads.common.sampling.flash import config
            if self.models != [BRANCH_MODEL] or prior_usd:
                raise AgentProviderError("expected independent Flash sampling")
            self.queue = flash_queue
            self.cfg = config(native=native)
            self.keep_alive(HTTP_CONCURRENCY)
        self._account()

    def shell_decisions(self, queue):
        if self.models != [DEFAULT_MODEL] or self.available is not None or queue is None:
            raise AgentProviderError("shell decisions require a fresh single-model client")
        self.queue = queue
        self.cfg.update(max_completion_tokens=SHELL_OUTPUT, decision_format="shell-v1")
        self.keep_alive(limit=HTTP_CONCURRENCY)

    def keep_alive(self, limit=4):
        """Bound simultaneous TLS handshakes and lease one Session per request."""
        import requests
        if not 1 <= limit <= self.limits["max_inflight_requests"] or (
                self.queue and (limit != HTTP_CONCURRENCY or self.connections is not None)):
            raise ValueError("invalid HTTP concurrency")
        self.connections = asyncio.Queue()
        for _ in range(limit):
            self.connections.put_nowait(requests.Session())
        self.slots = asyncio.Semaphore(limit)
        self.cfg.update(http_concurrency=limit)

    def _account(self, event=None, *, usd=0., tokens=0):
        # Historical clients reserve a ceiling. Flash journals dispatches
        # before sending and counts only confirmed usage, with unknowns separate.
        with open(self.ledger, "a+", encoding="utf-8",
                  opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600)) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            entries = [json.loads(line) for line in stream]
            if not entries:
                first = dict(graph=self.graph, event="initial", usd=self.prior, tokens=0)
                print(json.dumps(first), file=stream)
                entries = [first]
            if (entries[0]["event"] != "initial" or entries[0]["usd"] < self.prior
                    or any(e["graph"] != self.graph for e in entries)):
                raise AgentProviderError("wrong graph or initial reservation")
            self.cost = math.fsum(e["usd"] for e in entries)
            self.tokens = sum(e["tokens"] for e in entries)
            if self.flash and event is None:
                from evaluation.workloads.common.sampling.flash import dispatch_history
                policy = self.review.policy if self.review else None
                if any(e.get("configuration") != self.cfg or e.get("review_policy") != policy
                       for e in entries if e["event"] == "catalog"):
                    raise AgentProviderError("changed Flash configuration")
                self.dispatches = dispatch_history(entries)
                self.claimed = {e["request_id"] for e in entries if e["event"] == "receipt"}
            if event:
                if event["event"] == "resume" and event["reviewed_sha256"] != identity(entries):
                    raise AgentProviderError("Flash journal changed during review")
                over = not self.flash and (self.cost + usd > self.limits["max_cost_usd"]
                                           or self.tokens + tokens > self.limits["max_total_tokens"])
                if over and event["event"] == "reserve":
                    raise AgentProviderError("graph sampling budget exhausted")
                row = dict(event, graph=self.graph, usd=usd, tokens=tokens, index=len(entries))
                self.clean(row)
                print(json.dumps(row, allow_nan=False), file=stream)
                self.cost += usd
                self.tokens += tokens
            stream.flush()
            os.fsync(stream.fileno())
            if event:
                if over:
                    raise AgentProviderError("unanticipated charge above graph budget")
                return row["index"]

    async def _http(self, fn, *args, **kwargs):
        loop = asyncio.get_running_loop()
        if self.connections is None:
            return await loop.run_in_executor(self.http_pool, partial(fn, *args, **kwargs))
        session = await self.connections.get()
        try:
            method = getattr(session, fn.__name__)
            future = loop.run_in_executor(self.http_pool, partial(method, *args, **kwargs))
            if not self.queue:
                return await future
            # Cancelling an asyncio task cannot interrupt the socket in its
            # HTTP worker. Retain the lease until that worker actually exits.
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                self.queue.stopped.set()
                drain = asyncio.gather(future, return_exceptions=True)
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError:
                        continue
                raise
        finally:
            self.connections.put_nowait(session)

    async def _catalog(self):
        import requests
        async with self.lock:
            # Another branch may have failed the catalog check while we waited.
            self._check_running()
            if self.available is not None:
                return
            try:
                for attempt in range(4):
                    try:
                        response = await self._http(requests.get, self.url.rsplit("/", 1)[0] + "/api/pricing",
                                                    timeout=15, allow_redirects=False)
                        break
                    except requests.ConnectionError:
                        if self.queue or self.connections is None or attempt == 3:
                            raise
                data = response.json()
                if response.status_code != 200 or not data["success"] or data["group_ratio"] != {"default": 1}:
                    raise ValueError
                catalog = {x["model_name"]: x for x in data["data"]}
                available = [m for m in self.models if m in catalog
                             and catalog[m]["billing_mode"] == "tiered_expr"
                             and catalog[m]["billing_expr"] == self.pricing[m]
                             and "default" in catalog[m]["enable_groups"]]
                if not available:
                    raise ValueError
            except (requests.RequestException, AttributeError, ValueError, TypeError, KeyError, TimeoutError):
                raise AgentProviderError("EPCC pricing could not be verified") from None
            format_fields = {}
            if self.flash:
                format_fields = dict(configuration=self.cfg, http_concurrency=HTTP_CONCURRENCY)
                if self.review and self.review.policy:
                    format_fields["review_policy"] = self.review.policy
            elif self.cfg.get("decision_format") == "shell-v1":
                format_fields = dict(max_completion_tokens=SHELL_OUTPUT, decision_format="shell-v1",
                                     http_concurrency=self.cfg["http_concurrency"])
            self._account(dict(**format_fields, event="catalog", models=available, price_id=self.cfg["price_id"],
                               version_sha256=identity(data.get("pricing_version"))))
            self.available = available

    def _check_running(self):
        if self.queue and self.queue.halted:
            raise AgentProviderError("EPCC request queue stopped")

    async def decide(self, prompt, request_id):
        start = time.monotonic_ns()
        # Hold the slot across the entire decision, including rate backoff.
        async with self.slots:
            self._check_running()
            try:
                if self.flash:
                    if request_id in self.claimed:
                        raise AgentProviderError("duplicate Flash decision")
                    self.claimed.add(request_id)
                return await self._decision(prompt, request_id, start)
            except BaseException:
                # Stop before a waiting sibling can take the slot.
                if self.queue:
                    self.queue.stopped.set()
                    # A fatal last reply cannot complete a pending review. Wake
                    # its waiters so they observe the stop before any dispatch.
                    if self.review is not None:
                        self.review.resumed.set()
                raise

    def _failure(self, exc, response, data, attempt, index, start):
        """Record a safe reason and allow only a bounded retry of this same decision."""
        import requests
        from evaluation.workloads.common.sampling.request_queue import retry_delay

        finished = time.time_ns()
        status = response.status_code if response is not None else None
        reason = type(exc).__name__
        if status is not None and status != 200:
            reason = rejection(response)
        elif isinstance(exc, ValueError) and str(exc) in (
                "incomplete answer", "invalid shell header", "invalid shell body",
                "unexpected message count", "unverified model or request", "invalid token receipt",
                "invalid message", "credential echo", "no suggestion to adopt", "conflicting thinking settings",
                "invalid decision", "invalid probe", "unexpected command", "invalid persistent shell decision"):
            reason = str(exc)
        transient = (status in (429, 500, 502, 503, 504)
                     or status is None and isinstance(exc, (TimeoutError, requests.Timeout, requests.ConnectionError))
                     and not isinstance(exc, requests.exceptions.SSLError))
        delay = 0
        if transient and reason not in ("quota", "billing", "authentication", "invalid_request"):
            pause = retry_delay(response.headers if response is not None else {}, attempt)
            self.queue.pause(finished + pause)
            if attempt < 5 and not self.queue.halted:
                delay = pause
        diagnostic = dict(response_shape=response_shape(data, reason)) if status == 200 else {}
        if self.flash and status == 200:
            from evaluation.workloads.common.sampling.flash import rejected_shape
            diagnostic["response_shape"].update(rejected_shape(exc, data))
        if status == 400:
            diagnostic["rejection"] = rejected_request(response)
        row = dict(**diagnostic, event="unknown", reservation=index, status=status, http_peak=self.queue.peak,
                   error=reason, wait_ns=time.monotonic_ns()-start, retry_after_ns=delay, finished_ns=finished)
        if self.review is not None and not self.queue.halted:
            from evaluation.workloads.common.sampling.flash import MAX_ATTEMPTS, reviewable
            if attempt < MAX_ATTEMPTS and reviewable(row, native=self.native):
                row["review_required"] = True
                self.review.pending[index] = dict(attempt=attempt, error=reason, **row["response_shape"])
        self._account(row)
        if not delay and not row.get("review_required"):
            raise AgentProviderError(f"EPCC decision stopped ({status}, {reason})") from None

    async def _decision(self, prompt, request_id, start):
        import requests

        queued_ns = time.monotonic_ns() - start
        self.clean([prompt, request_id])
        if self.key in prompt or self.key in request_id:
            raise AgentProviderError("unsafe request")
        await self._catalog()
        # Journal each dispatch, including retries, before reaching the HTTP worker.
        pending = self.available.copy()
        retries = 4 if self.connections is not None else 0
        while pending:
            model = pending.pop(0)
            if model not in self.available:
                continue
            shell = self.cfg.get("decision_format") == "shell-v1"
            if self.flash:
                from evaluation.workloads.common.sampling.flash import ENDPOINT, count_dispatch, payload
                api, body = ENDPOINT, payload(prompt, native=self.native)
                held, reserved = 0., 0
            else:
                api, body = _payload(model, prompt)
                limit = self.cfg["max_completion_tokens"]
                if shell:
                    body["max_output_tokens"] = limit
                inp = len(canonical(body)) + 512
                if inp + limit > 128000:
                    raise AgentProviderError("prompt outside the supported pricing tier")
                held = (inp * max(RATES[model][0], RATES[model][3]) + limit * RATES[model][1])/1e6
                reserved = inp + limit
            info = dict(api=api, request_id=request_id, prompt_sha256=identity(prompt))
            if self.flash:
                info.update(body_sha256=identity(body))
            timeout = self.cfg.get("timeout_s", TIMEOUT)
            dispatch = {}
            if self.queue:
                arrival = time.monotonic_ns()
                started = await self.queue.admit()
                while self.review is not None and self.review.pending:
                    await self.review.wait(self)
                    self._check_running()
                    started = await self.queue.admit()
                self._check_running()
                dispatch = dict(started_ns=started, inflight=self.queue.active+1, attempt=5-retries,
                                queued_ns=queued_ns + time.monotonic_ns() - arrival)
                if self.flash:
                    dispatch["decision_attempt"] = count_dispatch(self.dispatches, info)
            index = self._account(dict(info, event="reserve", model=model, timeout_s=timeout, **dispatch),
                                  usd=held, tokens=reserved)
            status = None
            r = data = None
            if self.queue:
                self.queue.active += 1
                self.queue.peak = max(self.queue.peak, self.queue.active)
            try:
                r = await self._http(requests.post, self.url + "/" + api, json=body, timeout=timeout,
                                     allow_redirects=False, headers={"Authorization": "Bearer " + self.key})
                status = r.status_code
                if status != 200:
                    raise ValueError
                data = r.json()
                if self.key in json.dumps(data):
                    raise ValueError("credential echo")
                answer, meta = _answer(data, model, shell=shell, flash_prompt=prompt if self.flash else None,
                                       native=self.native)
                if shell and "adopt" in answer and "\nAn optional previously executed " not in prompt:
                    raise ValueError("no suggestion to adopt")
                self.clean(answer)
            except asyncio.CancelledError:
                if self.queue:
                    self._account(dict(event="unknown", reservation=index, status=None, http_peak=self.queue.peak,
                                       error="CancelledError", wait_ns=time.monotonic_ns()-start,
                                       retry_after_ns=0, finished_ns=time.time_ns()))
                raise
            except (requests.RequestException, TimeoutError, ValueError, AttributeError,
                    TypeError, IndexError, KeyError) as exc:
                if self.queue:
                    self._failure(exc, r, data, dispatch.get("decision_attempt", dispatch["attempt"]), index, start)
                    retries -= 1
                    pending.insert(0, model)
                    queued_ns = 0
                    continue
                self._account(dict(event="unknown", reservation=index, status=status,
                                   error=type(exc).__name__, wait_ns=time.monotonic_ns()-start))
                if retries and (isinstance(exc, requests.RequestException) or status in (200, 429, 500, 502, 504)):
                    retries -= 1
                    pending.insert(0, model)
                if status in (401, 403, 404, 503) and model in self.available:
                    self.available.remove(model)
                continue
            finally:
                if self.queue:
                    self.queue.active -= 1
            meta.update(info, observed_wait_ns=time.monotonic_ns()-start)
            tokens = meta["prompt_tokens"] + meta["completion_tokens"]
            finished = dict(finished_ns=time.time_ns(), http_peak=self.queue.peak) if self.queue else {}
            self._account(dict(meta, event="receipt", reservation=index, **finished), usd=meta["cost_usd"] - held,
                          tokens=tokens - reserved)
            if not self.flash and meta["completion_tokens"] > limit:
                # Keep the full receipt and debit, never execute an over-limit reply.
                raise AgentProviderError("response exceeded the requested output budget")
            if not self.flash and (meta["cost_usd"] > held or tokens > reserved or (shell and meta["prompt_tokens"] > inp)):
                raise AgentProviderError("token usage exceeded reservation")
            # A sibling's fatal error still permits settling an in-flight charge.
            # Do not dispatch a new shell command after that stop.
            if self.review is not None:
                await self.review.wait(self)
            self._check_running()
            return answer, meta
        raise AgentProviderError("no verified EPCC decision")
