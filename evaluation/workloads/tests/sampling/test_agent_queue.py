"""Check provider concurrency, accounting and failure paths without network access."""
import asyncio
from datetime import datetime, timezone
from email.utils import format_datetime
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from evaluation.workloads.common.sampling import agent_provider as epcc, request_queue as queue
from evaluation.workloads.common.sampling.rollout import provider_config
from evaluation.workloads.runner.events import identity
from evaluation.workloads.tests.epcc_fixtures import answer, response


def test_another_process_cannot_own_a_second_graph(tmp_path):
    script = """from evaluation.workloads.common.sampling.request_queue import sampling_lease
from pathlib import Path
import sys
with sampling_lease(Path(sys.argv[1])):
    pass
"""
    directory = tmp_path / "state"
    def child():
        return subprocess.run([sys.executable, "-EB", "-c", script, str(directory)],
                              capture_output=True, text=True, env={"PATH": os.defpath})
    with queue.sampling_lease(directory):
        result = child()
        assert result.returncode and "another EPCC graph" in result.stderr
    assert child().returncode == 0


@pytest.fixture
def clock(monkeypatch):
    stamps = [10**18]
    async def wait_for(waiter, seconds):
        waiter.close()
        until = stamps[0] + round(seconds*1e9)
        await asyncio.sleep(0)
        stamps[0] = max(until, stamps[0])
        raise asyncio.TimeoutError
    monkeypatch.setattr(queue, "time", SimpleNamespace(time_ns=lambda: stamps[0]))
    monkeypatch.setattr(epcc, "time", SimpleNamespace(time_ns=lambda: stamps[0], monotonic_ns=time.monotonic_ns))
    monkeypatch.setattr(queue, "asyncio", SimpleNamespace(Event=asyncio.Event, wait_for=wait_for,
                                                             TimeoutError=asyncio.TimeoutError))
    return stamps


def test_longest_pause_survives_a_process_restart(tmp_path, clock):
    first = queue.RequestQueue(tmp_path / "window")
    deadline = clock[0] + 12*10**9
    first.pause(deadline)
    first.pause(deadline - 3*10**9)
    assert asyncio.run(queue.RequestQueue(first.path).admit()) == deadline


def test_parse_server_delay_and_jitter(clock):
    then = datetime.fromtimestamp(clock[0]/1e9 + 7, timezone.utc)
    assert queue.retry_delay({"Retry-After": format_datetime(then, usegmt=True)}, 1) == 7*10**9
    assert 8e9 <= queue.retry_delay({"Retry-After": "invalid"}, 4) <= 9e9


@pytest.fixture
def client(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("EPCC_API_KEY", "private-fixture")
    sent, replies = [], []
    def request(self, method, url, **kwargs):
        if method == "GET":
            return response(data=dict(success=True, group_ratio={"default": 1}, data=[
                dict(model_name=epcc.DEFAULT_MODEL, enable_groups=["default"], billing_mode="tiered_expr",
                     billing_expr=epcc.PRICING[epcc.DEFAULT_MODEL])]))
        body = kwargs["json"]
        assert body["model"] == epcc.DEFAULT_MODEL and body["max_output_tokens"] == 4096
        sent.append((body["input"][0]["content"], clock[0]))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply() if callable(reply) else reply
    monkeypatch.setattr(requests.Session, "request", request)
    api = epcc.AgentProvider(tmp_path / "ledger", "graph", branch=True)
    api.shell_decisions(queue.RequestQueue(tmp_path / "window"))
    return api, sent, replies


def rows(api, event):
    return [r for r in map(json.loads, api.ledger.read_text().splitlines()) if r["event"] == event]


def test_six_branches_share_four_worker_slots_and_report_the_peak(client):
    api, sent, replies = client
    assert api.cfg == provider_config(open_ended=False) and api.connections.qsize() == queue.HTTP_CONCURRENCY == 4
    with pytest.raises(ValueError):
        api.keep_alive(limit=5)
    barrier = threading.Barrier(4, timeout=5)
    def synchronize():
        return answer(id=str(barrier.wait()))
    replies.extend([synchronize]*4 + [answer(id="fifth"), answer(id="sixth")])
    async def run():
        await asyncio.gather(*(api.decide(f"prompt-{i}", str(i)) for i in range(6)))
    asyncio.run(run())
    assert len(sent) == 6 and api.queue.peak == 4 and api.queue.active == 0
    debits = rows(api, "reserve")
    assert [d["inflight"] for d in debits[:4]] == [1, 2, 3, 4]
    assert all(0 < d["inflight"] <= 4 and d["queued_ns"] > 0 for d in debits)
    assert all(row["http_peak"] == 4 for row in rows(api, "receipt"))
    catalog, = rows(api, "catalog")
    assert catalog["http_concurrency"] == 4 and not {"rpm", "tpm", "limits_sha256"} & catalog.keys()


def test_global_retry_after_blocks_siblings_and_redebits(client, monkeypatch):
    api, sent, replies = client
    replies.extend([response(429, after=12), answer(), answer(id="other")])
    paused, pause = asyncio.Event(), api.queue.pause
    def notify(until):
        pause(until)
        paused.set()
    monkeypatch.setattr(api.queue, "pause", notify)
    async def run():
        async def sibling():
            await paused.wait()
            return await api.decide("second", "t1-1")
        return await asyncio.gather(api.decide("first", "t0-1"), sibling())
    results = asyncio.run(run())
    assert all(result[0]["command"] == "pwd" for result in results)
    assert sorted(s[0] for s in sent) == ["first", "first", "second"]
    assert all(stamp-sent[0][1] == 12*10**9 for _, stamp in sent[1:])
    debits = rows(api, "reserve")
    assert [d["attempt"] for d in debits if d["request_id"] == "t0-1"] == [1, 2]
    assert api.tokens == debits[0]["tokens"] + 60 and api.queue.active == 0
    assert "private-fixture" not in api.ledger.read_text()


def test_fatal_response_stops_waiters_but_accounts_for_in_flight_workers(client):
    api, sent, replies = client
    release = threading.Event()
    def late_answer():
        assert release.wait(5)
        return answer()
    replies.extend([late_answer, response(401)])
    async def run():
        work = asyncio.gather(api.decide("first", "a"), api.decide("second", "b"), return_exceptions=True)
        await asyncio.wait_for(api.queue.stopped.wait(), 5)
        release.set()
        return await work
    assert all(isinstance(r, epcc.AgentProviderError) for r in asyncio.run(run()))
    failure, = rows(api, "unknown")
    assert failure["error"] == "authentication" and len(sent) == 2 and len(rows(api, "receipt")) == 1
    assert api.queue.halted and not api.queue.active


def test_cancellation_keeps_lease_and_debit_until_worker_exits(client):
    api, sent, replies = client
    entered, release = threading.Event(), threading.Event()
    def delayed():
        entered.set()
        assert release.wait(5)
        return answer()
    replies.append(delayed)
    async def run():
        task = asyncio.create_task(api.decide("task", "a"))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await api.queue.stopped.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert api.queue.active == 1 and api.connections.qsize() == 3
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert len(sent) == 1 and api.tokens == rows(api, "reserve")[0]["tokens"]
    assert rows(api, "unknown")[0]["error"] == "CancelledError"
    assert not api.queue.active and api.connections.qsize() == 4


@pytest.mark.parametrize("bad,reason", [
    (answer(output=[]), "unexpected message count"),
    (answer("command"), "invalid shell header"),
    (answer(id=""), "unverified model or request"),
    (answer(usage=dict(input_tokens=10, output_tokens=20, total_tokens=42)), "invalid token receipt"),
])
def test_invalid_shell_receipt(bad, reason):
    with pytest.raises(ValueError, match=reason):
        epcc._answer(bad.json(), epcc.DEFAULT_MODEL, shell=True)


@pytest.mark.parametrize("bad,reason,event", [
    (response(402), "billing", "unknown"),
    (response(429, {"error": {"code": "insufficient_quota"}}), "quota", "unknown"),
    (answer("adopt"), "no suggestion to adopt", "unknown"),
    (answer(usage=dict(input_tokens=10, output_tokens=4097)), "output budget", "receipt"),
])
def test_permanent_error_stops_the_queue_without_reissuing(client, bad, reason, event):
    api, sent, replies = client
    replies.append(bad)
    with pytest.raises(epcc.AgentProviderError, match=reason):
        asyncio.run(api.decide("first", "first"))
    with pytest.raises(epcc.AgentProviderError, match="queue stopped"):
        asyncio.run(api.decide("second", "second"))
    assert len(sent) == 1 and api.tokens > 0
    assert [json.loads(line)["event"] for line in api.ledger.read_text().splitlines()] == [
        "initial", "catalog", "reserve", event]


def test_bad_parameter_stops_and_reports_only_known_metadata(client):
    api, sent, replies = client
    replies.append(response(400, dict(error=dict(
        param="max_output_tokens", type="invalid_request_error",
        code="private service text", message="private details"))))
    with pytest.raises(epcc.AgentProviderError, match="invalid_request"):
        asyncio.run(api.decide("first", "t0-1"))
    item, = rows(api, "unknown")
    assert item["rejection"] == dict(param="max_output_tokens", type="invalid_request_error", code="other")
    assert item["retry_after_ns"] == 0 and "private" not in api.ledger.read_text()
    assert api.queue.halted and len(sent) == 1
    gateway = response(400, dict(error=dict(code="", param="", message="upstream timeout: private input")))
    assert epcc.rejected_request(gateway) == dict(code="empty", param="empty", category="timeout")


def test_only_five_attempts_including_the_initial_one(client):
    api, sent, replies = client
    replies.extend([requests.Timeout(), response(503), response(502), response(500), response(504)])
    for request in ("first", "second"):
        with pytest.raises(epcc.AgentProviderError):
            asyncio.run(api.decide(request, request))
    assert [d["attempt"] for d in rows(api, "reserve")] == [1, 2, 3, 4, 5]
    assert api.tokens == sum(d["tokens"] for d in rows(api, "reserve"))
    assert len(sent) == 5 and rows(api, "unknown")[-1]["retry_after_ns"] == 0


def test_never_guess_between_two_candidate_commands():
    reply = answer().json()
    last = reply["output"][0]
    first = dict(last, content=[dict(type="output_text", text="attempt\nfalse")])
    reply["output"] = [first, last]
    with pytest.raises(ValueError, match="message count"):
        epcc._answer(reply, epcc.DEFAULT_MODEL, shell=True)
    first.update(phase="commentary")
    last.update(phase="final_answer")
    decision, meta = epcc._answer(reply, epcc.DEFAULT_MODEL, shell=True)
    assert decision["command"] == "pwd" and meta["response_sha256"] == identity(decision)


def test_http200_diagnostic_contains_only_counts_and_allowed_tags(client):
    api, _, replies = client
    secret = "untrusted reply text"
    replies.append(answer(id=secret, output=[
        dict(type="reasoning", id=secret),
        dict(type="message", phase=secret, content=[dict(type="output_text", text=secret)]),
        dict(type="message", phase="final_answer", status="completed", content=[dict(type=secret)]),
    ]))
    with pytest.raises(epcc.AgentProviderError, match="unexpected message count"):
        asyncio.run(api.decide("task", "t"))
    assert secret not in api.ledger.read_text()
    assert rows(api, "unknown")[0]["response_shape"] == dict(
        status="completed", input_tokens=20, output_tokens=10,
        message_count=2, output_types=["reasoning", "message", "message"], messages=[
            dict(status=None, phase="other", part_count=1, part_types=["output_text"]),
            dict(status="completed", phase="final_answer", part_count=1, part_types=["other"])])
    assert api.tokens == rows(api, "reserve")[0]["tokens"]
