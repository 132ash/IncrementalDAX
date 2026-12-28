"""Host-side EPCC JSON decisions, metered across sampling attempts of one graph."""
import asyncio
import fcntl
import json
import math
import os
import time
from functools import partial
from pathlib import Path

from .runner.events import canonical, identity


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


def _answer(data, model):
    expected = BRANCH_RESPONSE if model == BRANCH_MODEL else model
    if data.get("model") != expected or not isinstance(data.get("id"), str) or not data["id"]:
        raise ValueError("unverified model or request")
    usage = data["usage"]
    if model in (BRANCH_MODEL, FALLBACK):
        choice, = data["choices"]
        if choice["finish_reason"] != "stop":
            raise ValueError("incomplete answer")
        text = choice["message"]["content"]
        inp, out = usage["prompt_tokens"], usage["completion_tokens"]
        details = usage.get("prompt_tokens_details") or {}
    else:
        if data["status"] != "completed":
            raise ValueError("incomplete answer")
        text, = [part["text"] for item in data["output"] if item["type"] == "message"
                 for part in item["content"] if part["type"] == "output_text"]
        inp, out = usage["input_tokens"], usage["output_tokens"]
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
    text = text.strip()
    if text.startswith("```json\n") and text.endswith("```"):
        text = text[8:-3]
    decision = json.loads(text)
    if not isinstance(decision, dict):
        raise ValueError("expected JSON object")
    return decision, dict(model=model, prompt_tokens=inp, completion_tokens=out,
                          cache_hit_tokens=hits, cache_write_tokens=writes,
                          cost_usd=_price(model, inp, out, hits, writes),
                          response_sha256=identity(decision), provider_request_sha256=identity(data["id"]))


class AgentProvider:
    """One sampler owns an event loop. The private journal survives retries and crashes."""

    def __init__(self, ledger, graph, *, model=None, branch=False, http_pool=None, prior_usd=0.0):
        from .model_client import DEFAULT_PROFILE, LIMITS, Provider, assert_no_secrets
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
        self.key = os.environ.pop(self.provider.key_variable, "").strip()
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
        self._account()

    def keep_alive(self, limit=4):
        """Bound simultaneous TLS handshakes and lease one Session per request."""
        import requests
        if not 1 <= limit <= self.limits["max_inflight_requests"]:
            raise ValueError("invalid HTTP concurrency")
        self.connections = asyncio.Queue()
        for _ in range(limit):
            self.connections.put_nowait(requests.Session())
        self.slots = asyncio.Semaphore(limit)
        self.cfg.update(http_concurrency=limit)

    def _account(self, event=None, *, usd=0., tokens=0):
        # Debit the upper bound before sending. Refund only on verified receipts.
        # A lost response, crash or cancellation leaves the reservation in force.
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
            if event:
                over = (self.cost + usd > self.limits["max_cost_usd"]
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
            return await loop.run_in_executor(self.http_pool, partial(method, *args, **kwargs))
        finally:
            self.connections.put_nowait(session)

    async def _catalog(self):
        import requests
        async with self.lock:
            if self.available is not None:
                return
            try:
                for attempt in range(4):
                    try:
                        response = await self._http(requests.get, self.url.rsplit("/", 1)[0] + "/api/pricing",
                                                    timeout=15, allow_redirects=False)
                        break
                    except requests.ConnectionError:
                        if self.connections is None or attempt == 3:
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
            self._account(dict(event="catalog", models=available, price_id=self.cfg["price_id"],
                               version_sha256=identity(data.get("pricing_version"))))
            self.available = available

    async def decide(self, prompt, request_id):
        import requests
        start = time.monotonic_ns()
        self.clean([prompt, request_id])
        if self.key in prompt or self.key in request_id:
            raise AgentProviderError("unsafe request")
        await self._catalog()
        async with self.slots:
            # Every retry goes through a new reservation. Do not
            # retry invalid structured decisions or an unverified price.
            pending = self.available.copy()
            retries = 4 if self.connections is not None else 0
            while pending:
                model = pending.pop(0)
                if model not in self.available:
                    continue
                api, body = _payload(model, prompt)
                inp = len(canonical(body)) + 512
                if inp + MAX_OUTPUT > 128000:
                    raise AgentProviderError("prompt outside the supported pricing tier")
                held = (inp * max(RATES[model][0], RATES[model][3]) + MAX_OUTPUT * RATES[model][1])/1e6
                info = dict(api=api, request_id=request_id, prompt_sha256=identity(prompt))
                index = self._account(dict(info, event="reserve", model=model, timeout_s=TIMEOUT),
                                      usd=held, tokens=inp + MAX_OUTPUT)
                status = None
                try:
                    r = await self._http(requests.post, self.url + "/" + api, json=body, timeout=TIMEOUT,
                                         allow_redirects=False, headers={"Authorization": "Bearer " + self.key})
                    status = r.status_code
                    if status != 200:
                        raise ValueError
                    data = r.json()
                    if self.key in json.dumps(data):
                        raise AgentProviderError("credential echo")
                    answer, meta = _answer(data, model)
                    self.clean(answer)
                except (requests.RequestException, TimeoutError, ValueError, AttributeError,
                        TypeError, IndexError, KeyError) as exc:
                    self._account(dict(event="unknown", reservation=index, status=status,
                                       error=type(exc).__name__, wait_ns=time.monotonic_ns()-start))
                    if retries and (isinstance(exc, requests.RequestException) or status in (200, 429, 500, 502, 504)):
                        retries -= 1
                        pending.insert(0, model)
                    if status in (401, 403, 404, 503) and model in self.available:
                        self.available.remove(model)
                    continue
                meta.update(info, observed_wait_ns=time.monotonic_ns()-start)
                tokens = meta["prompt_tokens"] + meta["completion_tokens"]
                self._account(dict(meta, event="receipt", reservation=index), usd=meta["cost_usd"] - held,
                              tokens=tokens - inp - MAX_OUTPUT)
                if meta["cost_usd"] > held or tokens > inp + MAX_OUTPUT:
                    raise AgentProviderError("token usage exceeded reservation")
                return answer, meta
        raise AgentProviderError("no verified EPCC decision")
