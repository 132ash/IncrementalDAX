"""Exercise the host request ledger with workers that never start a CLI or a VM."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest

from evaluation.workloads import codex_ledger as ledger
from evaluation.workloads.request_queue import CODEX_STATE, RequestQueue, sampling_lease
from evaluation.workloads.runner.events import identity


CFG = dict(model="test", reserve_tokens=500000)


def invoke(prompt, request_id, index):
    return dict(role="inspect", command="pwd"), dict(
        prompt_tokens=50, completion_tokens=23, cache_hit_tokens=40,
        provider_request_sha256=identity(index), attempt_digest=identity([index]),
        model_observed=None, events=["thread.started", "turn.started", "item.completed", "turn.completed"])


def client(path, worker=invoke, pool=None):
    return ledger.CodexProvider(path/"ledger", "graph", cfg=CFG, queue=RequestQueue(path/"window"),
                                invoke=worker, pool=pool)


def entries(api):
    return [json.loads(row) for row in api.ledger.read_bytes().splitlines()]


def test_probe_and_sampler_cannot_own_two_queues(tmp_path):
    directory = tmp_path / CODEX_STATE.name
    with sampling_lease(directory):
        with pytest.raises(ValueError, match="another Codex CLI graph"):
            with sampling_lease(directory):
                pytest.fail("duplicate lease")


def test_four_process_leases_and_reconcile_in_completion_order(tmp_path):
    barrier = threading.Barrier(4, timeout=5)
    def worker(prompt, request_id, index):
        if int(request_id) < 4:
            barrier.wait()
        return invoke(prompt, request_id, index)

    async def run():
        return await asyncio.gather(*(api.decide("private", str(i)) for i in range(6)))

    with ThreadPoolExecutor(max_workers=4) as pool:
        api = client(tmp_path, worker, pool)
        results = asyncio.run(run())
    rows = entries(api)
    groups = ledger.reconcile("graph", rows, cfg=CFG)
    group, = groups
    assert api.queue.active == 0 and group["max_inflight"] == 4 and group["queued_ns"] > 0
    assert api.tokens == group["budget_tokens"] == 6 * 73 and group["cache_hit_tokens"] == 6 * 40
    assert group["cli_calls"] == 6 and not group["held_tokens"] and not group["stopped"]
    assert group["underlying_requests"] is group["estimated_usd"] is None
    assert "private" not in api.ledger.read_text() and "pwd" not in api.ledger.read_text()
    graph = dict(turns={"t": [dict(inference=m) for _, m in results]}, provider=CFG,
                 tokens=api.tokens, estimated_usd=None)
    assert ledger.graph_costs(graph, rows, groups)["decisions"] == 6
    with pytest.raises(ValueError):
        ledger.graph_costs(dict(graph, estimated_usd=0), rows, groups)
    with pytest.raises(ValueError):
        ledger.graph_costs(dict(graph, tokens=6 * 113), rows, groups)
    for index, mutation in [(1, dict(inflight=2)), (4, dict(attempt=2)), (6, dict(index=7)),
                            (-1, dict(peak=1)), (-1, dict(tokens=-500000))]:
        bad = rows.copy()
        bad[index] = dict(rows[index], **mutation)
        with pytest.raises(ValueError):
            ledger.reconcile("graph", bad, cfg=CFG)


def test_global_pause_and_unverified_debit(tmp_path, monkeypatch):
    def worker(prompt, request_id, index):
        if index == 1:
            raise ledger.CodexFailure("rate_limit", retry_after_ns=5_000_000)
        return invoke(prompt, request_id, index)

    api = client(tmp_path, worker)
    pause, blocked = api.queue.pause, asyncio.Event()
    def notify(until):
        pause(until)
        blocked.set()
    monkeypatch.setattr(api.queue, "pause", notify)

    async def run():
        first = asyncio.create_task(api.decide("a", "t0-1"))
        await blocked.wait()
        await asyncio.gather(first, api.decide("b", "t1-1"))

    asyncio.run(run())
    rows = entries(api)
    group, = ledger.reconcile("graph", rows, cfg=CFG)
    assert group["retries"] == 1 and group["held_tokens"] == CFG["reserve_tokens"]
    assert api.tokens == CFG["reserve_tokens"] + 146 and not group["stopped"]
    assert group["backoff_ns"] == 5_000_000 and group["queued_ns"] >= 5_000_000
    assert all(r["started_ns"] >= rows[2]["finished_ns"] + 5_000_000 for r in rows[3:] if r["event"] == "reserve")
    rows[2]["server_delay_ns"] += 1
    with pytest.raises(ValueError, match="service pause"):
        ledger.reconcile("graph", rows, cfg=CFG)


def test_failure_must_justify_retry_offline(tmp_path):
    from evaluation.workloads.codex_provider import provider_config

    def worker(prompt, request_id, index):
        if index == 1:
            raise ledger.CodexFailure("rate_limit", retry_after_ns=1_000_000)
        return invoke(prompt, request_id, index)

    api = client(tmp_path, worker)
    asyncio.run(api.decide("a", "t0-1"))
    rows = entries(api)
    with pytest.raises(ValueError, match="missing CLI failure"):
        ledger.verify_failures(tmp_path, "graph", rows)
    path = tmp_path / "cli/graph/1.json"
    path.parent.mkdir(parents=True)
    (tmp_path / "cli/login.sha256").write_text(identity("login"))
    receipt = dict(config=provider_config(), graph="graph", index=1, request_id="t0-1",
                   prompt_sha256=identity("a"), login=identity("login"), exit_code=1,
                   stdout="", last="", stderr="HTTP 429 retry-after: 1ms")
    path.write_text(json.dumps(receipt))
    ledger.verify_failures(tmp_path, "graph", rows)
    path.write_text(json.dumps(dict(receipt, stderr="HTTP 429 quota exceeded")))
    with pytest.raises(ValueError, match="wrong CLI rejection"):
        ledger.verify_failures(tmp_path, "graph", rows)


@pytest.mark.parametrize("error", ["quota", "authentication", "unverified_retries", "invalid_receipt"])
def test_fatal_errors_stop_and_reservations_survive_restart(tmp_path, error):
    def worker(*args):
        raise ledger.CodexFailure(error)
    api = client(tmp_path, worker)
    with pytest.raises(ledger.CodexFailure, match=error):
        asyncio.run(api.decide("a", "t0-1"))
    with pytest.raises(ledger.CodexFailure, match="queue_stopped"):
        asyncio.run(api.decide("b", "t1-1"))
    assert len(entries(api)) == 3
    other = client(tmp_path)
    asyncio.run(other.decide("a", "t0-1"))
    rows = entries(other)
    failed, success = ledger.reconcile("graph", rows, cfg=CFG)
    assert failed["stopped"] and not success["stopped"] and rows[-2]["attempt"] == 2
    assert other.tokens == CFG["reserve_tokens"] + 73
    with pytest.raises(ValueError):
        ledger.reconcile("graph", rows, cfg=dict(CFG, model="other"))


def test_no_sixth_dispatch_across_restart(tmp_path):
    def worker(*args):
        raise ledger.CodexFailure("timeout", retry_after_ns=1)
    api = client(tmp_path, worker)
    with pytest.raises(ledger.CodexFailure, match="timeout"):
        asyncio.run(api.decide("a", "t0-1"))
    other = client(tmp_path)
    with pytest.raises(ledger.CodexFailure, match="budget_exhausted"):
        asyncio.run(other.decide("a", "t0-1"))
    failed, stopped = ledger.reconcile("graph", entries(other), cfg=CFG)
    assert failed["stopped"] and stopped["stopped"] and failed["cli_calls"] == 5
    assert failed["retries"] == 4 and not stopped["cli_calls"] and other.tokens == 5 * CFG["reserve_tokens"]


def test_crash_with_outstanding_debit_still_limits_next_attempt(tmp_path, monkeypatch):
    api = client(tmp_path)
    asyncio.run(api.decide("a", "t0-1"))
    api.ledger.write_bytes(b"".join(api.ledger.read_bytes().splitlines(keepends=True)[:-1]))
    monkeypatch.setattr(ledger, "MAX_TOKENS", CFG["reserve_tokens"])
    other = client(tmp_path)
    with pytest.raises(ledger.CodexFailure, match="budget_exhausted"):
        asyncio.run(other.decide("b", "t1-1"))
    assert other.tokens == ledger.MAX_TOKENS
    assert all(g["stopped"] for g in ledger.reconcile("graph", entries(other), cfg=CFG))


@pytest.mark.parametrize("late_limit", [False, True])
def test_cancelled_task_keeps_slot_until_worker_reaps_process(tmp_path, late_limit):
    entered, release = threading.Event(), threading.Event()
    def worker(*args):
        entered.set()
        assert release.wait(5)
        if late_limit:
            raise ledger.CodexFailure("rate_limit", retry_after_ns=5_000_000_000)
        return invoke(*args)

    api = client(tmp_path, worker)
    async def run():
        task = asyncio.create_task(api.decide("a", "t0-1"))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await api.queue.stopped.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert api.queue.active == 1 and not task.done()
        release.set()
        with pytest.raises(ledger.CodexFailure if late_limit else asyncio.CancelledError):
            await task

    asyncio.run(run())
    group, = ledger.reconcile("graph", entries(api), cfg=CFG)
    assert group["stopped"] and group["held_tokens"] == CFG["reserve_tokens"] and not api.queue.active
    last = entries(api)[-1]
    if late_limit:
        assert RequestQueue(api.queue.path).resume_ns == last["finished_ns"] + 5_000_000_000
    else:
        assert last["error"] == "cancelled"
