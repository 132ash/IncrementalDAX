"""Exercise the host request ledger with workers that never start a CLI or a VM."""
import asyncio
import json
import threading

import pytest

from evaluation.archive.workloads import codex_ledger as ledger
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.runner.events import identity


CFG = dict(model="test", reserve_tokens=500000)


def invoke(prompt, request_id, index):
    return dict(role="inspect", command="pwd"), dict(
        prompt_tokens=50, completion_tokens=23, cache_hit_tokens=40,
        provider_request_sha256=identity(index), attempt_digest=identity([index]),
        model_observed=None, events=["thread.started", "turn.started", "item.completed", "turn.completed"])


def client(path, worker=invoke):
    return ledger.CodexProvider(path/"ledger", "graph", cfg=CFG, queue=RequestQueue(path/"window"),
                                invoke=worker)


def entries(api):
    return [json.loads(row) for row in api.ledger.read_bytes().splitlines()]


def test_failure_must_justify_retry_offline(tmp_path):
    from evaluation.archive.workloads.codex_provider import provider_config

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
