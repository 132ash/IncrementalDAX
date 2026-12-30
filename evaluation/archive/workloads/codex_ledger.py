"""One host queue, durable token reservations and offline checks for Codex CLI sampling."""
import asyncio
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import re
import time

from evaluation.workloads.common.sampling.request_queue import HTTP_CONCURRENCY, retry_delay
from evaluation.workloads.runner.events import canonical, check, identity, number

MAX_TOKENS = 20_000_000
MAX_ATTEMPTS = 5
TRANSIENT = {"rate_limit", "unavailable", "timeout"}
DIGESTS = {"attempt_digest", "provider_request_sha256", "prompt_sha256", "response_sha256"}
META_KEYS = DIGESTS | {"prompt_tokens", "completion_tokens", "cache_hit_tokens", "events",
                       "model_observed", "request_id", "observed_wait_ns"}


class CodexFailure(RuntimeError):
    """A classified CLI failure. Only verified, single-attempt transients may retry."""
    def __init__(self, reason, *, retry_after_ns=None):
        if not re.fullmatch("[a-z_]{1,64}", reason):
            reason = "invalid_receipt"
        if retry_after_ns is not None and (type(retry_after_ns) is not int or retry_after_ns < 0):
            reason, retry_after_ns = "invalid_receipt", None
        self.reason, self.retry_after_ns = reason, retry_after_ns
        super().__init__(reason)


def _usage(meta, seen):
    check(meta.keys() == META_KEYS and all(re.fullmatch("[a-f0-9]{64}", meta[k]) for k in DIGESTS)
          and meta["provider_request_sha256"] not in seen, "invalid or reused CLI receipt")
    inp, out, hit, wait = (number(meta[k], k) for k in (
        "prompt_tokens", "completion_tokens", "cache_hit_tokens", "observed_wait_ns"))
    model = meta["model_observed"]
    check(inp and out and wait and hit <= inp and (model is None or isinstance(model, str) and model)
          and isinstance(meta["events"], list) and meta["events"]
          and all(isinstance(e, str) and e for e in meta["events"]), "invalid CLI usage or events")
    seen.add(meta["provider_request_sha256"])
    return inp + out


def check_receipt(meta, answer, request_id, seen, query=None):
    check(meta["request_id"] == request_id and meta["response_sha256"] == identity(answer)
          and (query is None or meta["prompt_sha256"] == identity(query)), "wrong CLI decision or history")
    return _usage(meta, seen)


def amounts(entries):
    """Cached input is a subset. Subscription usage has no inferred USD price."""
    receipts = [e["meta"] for e in entries if e["event"] == "receipt"]
    calls = sum(e["event"] == "reserve" for e in entries)
    budget = sum(e["tokens"] for e in entries)
    usage = {k: sum(m[k] for m in receipts) for k in ("prompt_tokens", "completion_tokens", "cache_hit_tokens")}
    return dict(cli_calls=calls, underlying_requests=None, provider_attempts=calls,
                provider_receipts=len(receipts), provider_unknown=calls - len(receipts),
                budget_tokens=budget, held_tokens=budget - usage["prompt_tokens"] - usage["completion_tokens"],
                estimated_usd=None, **usage)


def _attempt_key(row):
    return row["request_id"], row["prompt_sha256"]


def reconcile(label, entries, *, cfg, seen=None, schedule=None):
    """Reconstruct slots, queue pauses, debits and retries, including crashed attempts."""
    check(entries and entries[0]["event"] == "start" and number(cfg["reserve_tokens"], "reserve_tokens"),
          "missing Codex registration")
    seen = set() if seen is None else seen
    groups, counts = [], Counter()
    budget = previous = resume = 0
    starts = [i for i, e in enumerate(entries) if e["event"] == "start"]
    for start, end in zip(starts, starts[1:] + [len(entries)]):
        first = entries[start]
        check(first["cfg"] == cfg and not first["tokens"] and first["started_ns"] >= previous,
              "changed CLI configuration or overlapping attempts")
        active, issued, pending = {}, set(), {}
        peak = queued = backoff = retries = 0
        stopped = False
        for i in range(start, end):
            row = entries[i]
            kind = row["event"]
            check(row["graph"] == label and number(row["index"], "index") == i and type(row["tokens"]) is int,
                  "invalid CLI ledger sequence")
            budget += row["tokens"]
            check(0 <= budget <= MAX_TOKENS, "CLI budget exceeded")
            if i == start:
                previous = number(first["started_ns"], "started_ns")
                continue
            if kind == "reserve":
                now = number(row["started_ns"], "started_ns")
                key = _attempt_key(row)
                name, digest = key
                counts[key] += 1
                prior = pending.pop(name, None)
                check(not stopped and now >= max(previous, resume)
                      and row["tokens"] == cfg["reserve_tokens"]
                      and number(row["inflight"], "inflight") == len(active)+1 <= HTTP_CONCURRENCY
                      and number(row["attempt"], "attempt") == counts[key] <= MAX_ATTEMPTS
                      and re.fullmatch("[a-f0-9]{64}", digest)
                      and first["started_ns"] <= row["arrival_ns"] <= row["queued_at_ns"] <= now
                      and number(row["queued_ns"], "queued_ns") == now - row["queued_at_ns"],
                      "invalid CLI reservation, queue or attempt")
                if prior:
                    check(_attempt_key(prior) == key and row["arrival_ns"] == prior["arrival_ns"]
                          and row["queued_at_ns"] == prior["failed_ns"], "changed CLI retry")
                    retries += 1
                else:
                    check(name not in issued and row["queued_at_ns"] == row["arrival_ns"], "reissued decision")
                    issued.add(name)
                queued += row["queued_ns"]
                previous = now
                active[i] = row
                peak = max(peak, len(active))
                continue
            debit = active.pop(number(row["reservation"], "reservation"), None)
            now = number(row["finished_ns"], "finished_ns")
            check(debit and now >= previous and number(row["peak"], "peak") == peak,
                  "unmatched CLI completion or changed peak")
            previous = now
            if kind == "receipt":
                meta = row["meta"]
                n = _usage(meta, seen)
                check(_attempt_key(meta) == _attempt_key(debit) and n <= debit["tokens"]
                      and row["tokens"] == n - debit["tokens"]
                      and meta["observed_wait_ns"] == now - debit["arrival_ns"], "invalid CLI settlement")
                continue
            check(kind == "unknown" and not row["tokens"] and re.fullmatch("[a-z_]{1,64}", row["error"]),
                  "unverified CLI debit refund")
            delay = number(row["retry_after_ns"], "retry_after_ns")
            service = row["server_delay_ns"]
            if row["error"] in TRANSIENT:
                if service is not None:
                    check(delay == max(1, number(service, "server_delay_ns")), "ignored service pause")
                else:
                    lower = 2 ** (debit["attempt"]-1) * 10**9
                    check(lower <= delay <= lower + 10**9, "invalid CLI backoff")
                backoff += max(0, now + delay - max(resume, now))
                resume = max(resume, now + delay)
                if debit["attempt"] < MAX_ATTEMPTS:
                    pending[debit["request_id"]] = dict(debit, failed_ns=now)
                    continue
            else:
                check(not delay, "retry on permanent CLI failure")
            stopped = True
        if schedule is not None and issued:
            schedule.append((entries[start+1]["started_ns"], max(previous, resume)))
        groups.append(dict(graph=label, attempt=len(groups)+1, start=start, max_inflight=peak, queued_ns=queued,
                           retries=retries, backoff_ns=backoff, stopped=bool(stopped or active or pending or not issued),
                           **amounts(entries[start:end])))
    return groups


def verify_failures(base, label, entries):
    """Recheck failed CLI attempts, especially the evidence authorizing a retry."""
    from evaluation.archive.workloads.codex_provider import load_attempt, parse

    for row in entries:
        if row["event"] != "unknown":
            continue
        index = row["reservation"]
        try:
            receipt = load_attempt(base, label, index, entries[index])
        except FileNotFoundError:
            # A process killed before it wrote its private receipt can retain
            # a debit. It cannot authorize a retry or a token refund.
            check(row["error"] not in TRANSIENT and not row.get("attempt_digest"),
                  "missing CLI failure receipt")
            continue
        if row.get("attempt_digest") is not None:
            check(row["attempt_digest"] == identity(receipt), "changed CLI failure receipt")
        try:
            parse(receipt)
        except CodexFailure as exc:
            check(row["error"] == exc.reason and row["server_delay_ns"] == exc.retry_after_ns,
                  "wrong CLI rejection or service delay")
            continue
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
        check(row["error"] in ("cancelled", "invalid_receipt"), "unsubstantiated CLI retry")


def graph_costs(graph, entries, groups):
    """All attempts consume budget. Only the final complete attempt supplies decisions."""
    start = groups[-1]["start"]
    meta = [t["inference"] for path in graph["turns"].values() for t in path]
    receipts = [e["meta"] for e in entries[start:] if e["event"] == "receipt"]
    usage = amounts(entries)
    check(not groups[-1]["stopped"] and entries[start]["cfg"] == graph["provider"]
          and meta and Counter(map(identity, meta)) == Counter(map(identity, receipts))
          and graph["tokens"] == usage["budget_tokens"] and graph["estimated_usd"] is None,
          "CLI graph and cumulative ledger differ")
    return dict(models=graph["provider"]["model"], decisions=len(meta), **usage)


class CodexProvider:
    """Own a single graph under sampling_lease. The worker reaps the CLI tree before returning."""
    cost = None

    def __init__(self, ledger, graph, *, cfg, queue, invoke, pool=None):
        self.ledger, self.graph, self.cfg = Path(ledger), graph, cfg
        self.queue, self.invoke, self.pool = queue, invoke, pool
        self.slots = asyncio.Semaphore(HTTP_CONCURRENCY)
        self.seen, self.issued = set(), set()
        self.ledger.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = self.ledger.read_bytes() if self.ledger.exists() else b""
        entries = [json.loads(line) for line in data.splitlines()]
        self.index, self.offset = len(entries), len(data)
        if entries:
            check(data.endswith(b"\n"), "truncated CLI ledger")
            intervals = []
            reconcile(graph, entries, cfg=cfg, seen=self.seen, schedule=intervals)
            if intervals:
                self.queue.pause(intervals[-1][1])
        self.counts = Counter(_attempt_key(e) for e in entries if e["event"] == "reserve")
        self.tokens = amounts(entries)["budget_tokens"]
        self.reserve = number(cfg["reserve_tokens"], "reserve_tokens")
        check(self.reserve and not queue.active and not queue.peak and not queue.halted, "invalid CLI queue")
        self._append("start", cfg=cfg, started_ns=time.time_ns())

    def _append(self, event, tokens=0, **fields):
        record = canonical(dict(event=event, index=self.index, graph=self.graph, tokens=tokens, **fields)) + b"\n"
        with open(self.ledger, "ab", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600)) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            check(os.fstat(stream.fileno()).st_size == self.offset, "CLI ledger changed concurrently")
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())
        self.offset += len(record)
        self.index += 1
        self.tokens += tokens
        return self.index - 1

    def _running(self):
        if self.queue.halted:
            raise CodexFailure("queue_stopped")

    async def decide(self, prompt, request_id):
        from evaluation.workloads.common.sampling.model_client import assert_no_secrets
        arrival = time.time_ns()
        try:
            async with self.slots:
                self._running()
                assert_no_secrets([prompt, request_id])
                check(request_id not in self.issued, "reissued CLI decision")
                self.issued.add(request_id)
                return await self._decision(prompt, request_id, arrival)
        except BaseException:
            self.queue.stopped.set()
            raise

    async def _call(self, prompt, request_id, index):
        worker = asyncio.get_running_loop().run_in_executor(self.pool, self.invoke, prompt, request_id, index)
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Cancelling the coroutine cannot stop a child process. Do not
            # release its token or concurrency reservation while it is live.
            self.queue.stopped.set()
            drain = asyncio.gather(worker, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    continue
            # A sibling's cancellation must not erase an outstanding
            # service-mandated pause when the worker eventually exits.
            if not worker.cancelled() and isinstance(worker.exception(), CodexFailure):
                raise worker.exception() from None
            raise

    async def _decision(self, prompt, request_id, arrival):
        from evaluation.workloads.common.sampling.model_client import assert_no_secrets
        key = request_id, identity(prompt)
        queued_at = arrival
        while True:
            now = await self.queue.admit()
            self._running()
            attempt = self.counts[key] + 1
            if attempt > MAX_ATTEMPTS or self.tokens + self.reserve > MAX_TOKENS:
                raise CodexFailure("budget_exhausted")
            self.counts[key] = attempt
            index = self._append("reserve", self.reserve, request_id=request_id, prompt_sha256=key[1],
                                 arrival_ns=arrival, queued_at_ns=queued_at, started_ns=now, queued_ns=now-queued_at,
                                 inflight=self.queue.active+1, attempt=attempt)
            self.queue.active += 1
            self.queue.peak = max(self.queue.peak, self.queue.active)
            try:
                answer, details = await self._call(prompt, request_id, index)
                finished = time.time_ns()
                assert_no_secrets(answer)
                meta = dict(**details, prompt_sha256=key[1], response_sha256=identity(answer),
                            request_id=request_id, observed_wait_ns=finished-arrival)
                n = check_receipt(meta, answer, request_id, self.seen, prompt)
                check(n <= self.reserve, "CLI usage exceeds reservation")
            except (Exception, asyncio.CancelledError) as exc:
                finished = time.time_ns()
                error = exc if isinstance(exc, CodexFailure) else CodexFailure(
                    "cancelled" if isinstance(exc, asyncio.CancelledError) else "invalid_receipt")
                delay = 0
                if error.reason in TRANSIENT:
                    delay = (retry_delay({}, attempt) if error.retry_after_ns is None
                             else max(1, error.retry_after_ns))
                    self.queue.pause(finished + delay)
                self._append("unknown", reservation=index, error=error.reason, peak=self.queue.peak,
                             finished_ns=finished, retry_after_ns=delay, server_delay_ns=error.retry_after_ns,
                             attempt_digest=getattr(error, "attempt_digest", None))
                if isinstance(exc, asyncio.CancelledError):
                    raise
                if not delay or attempt == MAX_ATTEMPTS or self.queue.halted:
                    raise error from None
                queued_at = finished
                continue
            finally:
                self.queue.active -= 1
            self._append("receipt", n-self.reserve, reservation=index, meta=meta, peak=self.queue.peak,
                         finished_ns=finished)
            self._running()
            return answer, meta
