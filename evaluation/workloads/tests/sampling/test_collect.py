"""Stage ordering, batch resume and integration with the live client's ledger format."""
import asyncio
from contextlib import nullcontext
import json
import subprocess
from types import SimpleNamespace

import pytest

from evaluation.workloads import isolation
from evaluation.workloads.common.sampling import flash
from evaluation.workloads.common.sampling.agent_provider import AgentProvider
from evaluation.workloads.common.graphs.portable import export
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.common.graphs.rollout_inventory import check_registration, register, registration
from evaluation.workloads.runner import run
from evaluation.workloads.runner.backends import CLEAR_BUILD
from evaluation.workloads.runner.events import identity
from evaluation.workloads.common.sampling import collect
from evaluation.workloads.common.sampling.billing import reconcile
from evaluation.workloads.tests.epcc_fixtures import (
    answer, catalog, mock_epcc, native_reply, reply, response, scripted_http,
)
from evaluation.workloads.tests.fixtures import clean_service


def batch(base, monkeypatch):
    for key in run.API_KEYS:
        monkeypatch.delenv(key, raising=False)
    register(base, flash=True, pilot="maven")
    mock_epcc(monkeypatch, lambda data: pytest.fail("unexpected decision"), native=True)
    probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(base / "queue"),
                         key="fixture-secret", native=True)
    asyncio.run(probe.decide(flash.NATIVE_PROBE, "probe"))
    upstream = base / "upstream"
    upstream.mkdir()
    (upstream / "target.json").write_text("{}")
    return upstream


def test_resume_keeps_old_registration_and_only_changes_concurrency(tmp_path):
    old = tmp_path / "registration.json"
    rows = [dict(row, http_concurrency=1) for row in registration(flash=False)]
    original = json.dumps(rows)
    old.write_text(original)
    with pytest.raises(ValueError, match="registration changed"):
        check_registration(tmp_path, flash=False)
    register(tmp_path, flash=False)
    register(tmp_path, flash=False)
    assert old.read_text() == original
    assert json.loads((tmp_path / "registration-resume.json").read_bytes()) == registration(flash=False)
    rows[-1]["limits"]["max_usd"] += 1
    old.write_text(json.dumps(rows))
    with pytest.raises(ValueError, match="registration changed"):
        register(tmp_path, flash=False)


@pytest.mark.parametrize("archived", flash.ARCHIVED)
def test_archived_flash_transport_is_only_available_for_gap_reports(tmp_path, archived):
    from evaluation.workloads.common.graphs import sampling
    from evaluation.workloads.common.graphs.rollout_inventory import FLASH_REGISTRATION

    rows = registration(flash=True, protocol=None)
    assert rows[0]["response_format"] == "json_schema" and rows[0]["output_sha256"]
    for row in rows:
        del row["output_sha256"], row["response_format"], row["history_format"], row["format_sha256"]
        del row["require_reasoning_evidence"], row["feedback_rules_sha256"]
        row.update(flash.config(archived=archived))
    (tmp_path / FLASH_REGISTRATION).write_text(json.dumps(rows))
    report = sampling.tables(tmp_path, report_incomplete=True)
    assert all(r["registration_digest"] and r["status"] == "missing" for r in report["manifest"])
    with pytest.raises(ValueError, match="registration changed"):
        check_registration(tmp_path, flash=True)
    before = sampling.tables(tmp_path, before_freeze=True, report_incomplete=True)
    assert all(r["status"] == "invalid_registration" for r in before["manifest"])
    expected = "text" if archived == flash.TEXT_TURNS else archived
    assert flash.payload("{}", archived=archived)["response_format"] == {"type": expected}


def test_gate_precedes_preparation_and_any_export(tmp_path, monkeypatch):
    upstream = batch(tmp_path, monkeypatch)
    monkeypatch.setattr(collect, "sampling_lease", nullcontext)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("launched a subprocess"))
    with pytest.raises(ValueError, match="missing EPCC credential"):
        collect.collect(tmp_path)
    with pytest.raises(ValueError, match="isolated"):
        collect.offline(tmp_path, None)
    monkeypatch.setattr(isolation, "require_offline", lambda: None)
    with pytest.raises(ValueError, match="0/3"):
        collect.offline(tmp_path, None)
    source = upstream / "sample/maven-rollout-bpo/trajectory.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps(dict(task="maven", strategy="rollout-bpo", origin=flash.ORIGIN)))
    with pytest.raises(ValueError, match="complete batch verification"):
        export(source, tmp_path / "frozen")
    assert not (tmp_path / "frozen").exists()


def test_sampling_stages_are_separate_and_stop_on_first_failure(tmp_path, monkeypatch):
    upstream = batch(tmp_path, monkeypatch)
    monkeypatch.setenv("EPCC_API_KEY", "test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unused")
    from evaluation.workloads.common.sampling import release
    monkeypatch.setattr(release, "idle", lambda _: None)
    monkeypatch.setattr(run, "next_sample", lambda base, label: None)
    attempted = []
    def simulate(args, *, check, env):
        assert check and "DEEPSEEK_API_KEY" not in env
        stage = args[args.index(collect.RUN)+1]
        assert stage in ("prepare", "sample")
        if stage == "prepare":
            assert "EPCC_API_KEY" not in env and args[-2] == "A"
            return
        assert env["EPCC_API_KEY"] == "test"
        label = "-".join(args[-3:-1])
        attempted.append(label)
        folder = upstream / "sample" / label
        folder.mkdir(parents=True)
        if len(attempted) == 3:
            receipt = dict(variant="A", status="FAIL", service_cleanup=clean_service())
            (folder / "result.json").write_text(json.dumps(receipt))
            raise subprocess.CalledProcessError(1, args)
    monkeypatch.setattr(collect, "verified", lambda s: None)
    monkeypatch.setattr(subprocess, "run", simulate)
    with pytest.raises(subprocess.CalledProcessError):
        collect.collect(tmp_path)
    assert attempted == [r["graph"] for r in check_registration(tmp_path, flash=True)[:3]]
    assert (upstream / "failed" / (attempted[-1] + "-1") / "result.json").exists()
    assert len(list((upstream / "sample").iterdir())) == 2
    assert not (tmp_path / "frozen").exists()


def test_disallow_legacy_trace_with_clear_installation(tmp_path, monkeypatch):
    path = tmp_path / "target.json"
    path.write_text(json.dumps(dict(optimization_build=CLEAR_BUILD)))
    args = SimpleNamespace(arm="S", replay=True, target=path, task="maven", clear_cache=False)
    monkeypatch.setattr(run, "read_graph", lambda path: dict(task=args.task, strategy="branch-bpo"))
    with pytest.raises(ValueError, match="expected a rollout"):
        asyncio.run(run.execute(args))


def test_recompute_real_client_journal_with_a_retry(tmp_path, monkeypatch):
    import requests
    from evaluation.workloads.common.sampling import agent_provider as api
    monkeypatch.setenv("EPCC_API_KEY", "fixture-key")
    replies = iter([response(data=dict(success=True, group_ratio={"default": 1}, data=[
        dict(model_name=api.DEFAULT_MODEL, billing_mode="tiered_expr", billing_expr=api.GPT,
             enable_groups=["default"])])), response(503, after=0), answer()])
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: next(replies))
    name = "maven-rollout-bpo"
    client = AgentProvider(tmp_path / "costs.jsonl", name, branch=True)
    client.shell_decisions(RequestQueue(tmp_path / "window"))
    asyncio.run(client.decide("task", "trunk0-1"))
    entries = list(map(json.loads, client.ledger.read_text().splitlines()))
    groups, overflow = reconcile(name, entries, set())
    group, = groups
    assert not overflow and group["retries"] == 1 and group["max_inflight"] == 1
    assert group["provider_unknown"] == group["provider_receipts"] == 1
    assert not group["stopped"] and group["held_usd"] == pytest.approx(entries[2]["usd"])


@pytest.mark.parametrize("epcc", [True])
def test_release_only_complete_unreferenced_task_layers(tmp_path, monkeypatch, epcc):
    from evaluation.workloads.common.sampling import release

    monkeypatch.setattr(release, "sampling_lease", nullcontext)
    monkeypatch.setattr(release, "idle", lambda _: None)
    register(tmp_path, codex=not epcc, flash=epcc)
    u = tmp_path / "upstream"
    runtime = u / "runtime"
    cache = u / "prepared-caches"
    root = cache / "agentenv-upstream" / ("a"*16 + "-test")
    root.mkdir(parents=True)
    (u / "target.json").write_text(json.dumps(dict(runtime_root=str(runtime), image_cache_root=str(cache))))
    payload = root / "payload"
    payload.touch()
    key = "a"*64
    pointer = root.parent / (key+".json")
    prepared = dict(spec=dict(backend="agentenv-upstream"), root=str(root), cleanup=clean_service(),
                    files=[dict(path="payload", device=payload.stat().st_dev, inode=payload.stat().st_ino)])
    pointer.write_text(json.dumps(prepared))
    (root / "prepared.json").write_bytes(pointer.read_bytes())
    layers = []
    registered = check_registration(tmp_path, codex=not epcc, flash=epcc)
    for i, row in enumerate(registered[:3]):
        folder = u / "sample" / row["graph"]
        folder.mkdir(parents=True)
        layers.append(runtime / "agentenv-upstream" / f"{i:016x}")
        layers[-1].mkdir(parents=True)
        (layers[-1] / "payload").hardlink_to(payload)
        data = dict(status="PASS", variant="A", backend="agentenv-upstream", graph_id="test",
                    input_digest=row["input_digest"], prepared_cache_verified=True,
                    build_id=release.rollout.BUILDS["A"], runtime=str(layers[-1]), service_cleanup=clean_service(),
                    prepared_cache_key=key, prepared_cache_root=str(root))
        (folder / "result.json").write_text(json.dumps(data))
        trajectory = dict(digest="test")
        if epcc:
            trajectory.update({k: row[k] for k in ("protocol", "shell_policy", "task", "strategy", "limits",
                                                    "schedule", "capacity")})
            trajectory.update(registration_digest=identity(registered), native=True,
                              input=dict(input_digest=row["input_digest"]))
        (folder / "trajectory.json").write_text(json.dumps(trajectory))
    extra = tmp_path / "foreign"
    extra.hardlink_to(payload)
    with pytest.raises(ValueError, match="referenced image"):
        release.release_completed(tmp_path, "maven")
    assert extra.exists() and payload.exists() and pointer.exists() and all(p.exists() for p in layers)
    extra.unlink()
    release.release_completed(tmp_path, "maven")
    assert not any(p.exists() for p in layers + [root, pointer])
    assert (u / "released/maven.json").is_file() and (folder / "trajectory.json").exists()


def test_flash_retry_preserves_request_and_separates_unverified_usage(tmp_path, monkeypatch):
    from evaluation.workloads.common.sampling.billing import flash_ledger

    final = reply(1, "inspect", "pwd")
    final["reasoning_effort"] = "high"
    scripted_http(monkeypatch, [response(429, after=0), response(data=final)])
    client = flash.client(tmp_path / "flash/probe.jsonl", "probe", RequestQueue(tmp_path / "window"),
                          key="fixture-secret")
    asyncio.run(client.decide(flash.PROBE, "probe"))
    flash.verify_probe(tmp_path)
    entries = list(map(json.loads, client.ledger.read_bytes().splitlines()))
    row, errors = {}, []
    group, = flash_ledger("probe", entries, set(), [], row, errors)
    assert not group["stopped"] and row["retries"] == row["provider_unknown"] == 1
    assert row["verified_tokens"] == 130000 and row["effort_confirmed"] == 1
    assert errors[0]["reason"] == "rate_limit" and "held_usd" not in errors[0]
    altered = [*entries[:3], dict(entries[3], status=200, error="JSONDecodeError"), *entries[4:]]
    client.ledger.write_text("".join(json.dumps(e) + "\n" for e in altered))
    with pytest.raises(ValueError, match="probe retry"):
        flash.verify_probe(tmp_path)
    entries[2]["body_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="changed retry"):
        flash_ledger("probe", entries, set(), [], {}, [])


def test_receipt_review_requires_proof_before_same_request_resumes(tmp_path, monkeypatch):
    from evaluation.workloads.common.sampling.billing import flash_ledger

    bad = reply(1)
    bad["choices"][0]["message"]["content"] += "<tag>"
    scripted_http(monkeypatch, [response(data=bad), response(data=reply(2))])
    client = flash.client(tmp_path / "trace.jsonl", "graph", RequestQueue(tmp_path / "window"), key="fixture-secret")
    async def confirm(pending):
        return sorted(pending) == [2]
    client.review = flash.ReceiptReview(confirm)
    asyncio.run(client.decide("{}", "t0-1"))
    entries = list(map(json.loads, client.ledger.read_bytes().splitlines()))
    row, errors = {}, []
    group, = flash_ledger("graph", entries, set(), [], row, errors)
    assert not group["stopped"] and row["reviewed"] == row["retries"] == row["provider_unknown"] == 1
    assert errors[0]["suffix_kind"] == "tag" and errors[0]["suffix_chars"] == 5 and errors[0]["repeats"] == 0
    assert row["verified_tokens"] == 130000
    altered = [*entries[:4], dict(entries[4], reviewed_sha256="0"*64), *entries[5:]]
    with pytest.raises(ValueError, match="reviewed Flash journal"):
        flash_ledger("graph", altered, set(), [], {}, [])
    entries[4]["reservations"] = []
    with pytest.raises(ValueError, match="invalid Flash receipt review"):
        flash_ledger("graph", entries, set(), [], {}, [])


def test_maven_fork_retries_only_rejected_decision_and_audits_automatic_review(tmp_path, monkeypatch):
    from evaluation.workloads.common.sampling.billing import flash_ledger

    label = "maven-rollout-bpo"
    registration = dict(scope="maven-fork")
    client = flash.client(tmp_path / "fork.jsonl", label, RequestQueue(tmp_path / "queue"),
                          key="fixture-secret", **registration)
    bad = reply(2, "attempt", "echo untrusted")
    bad["choices"][0]["message"]["content"] *= 2
    extra = reply(3)
    extra["choices"][0]["message"]["content"] = '{"action":"submit","command":null,"untrusted":true}'
    sent = scripted_http(monkeypatch, [response(data=r) for r in (reply(1, "inspect", "pwd"), bad, extra, reply(4))])
    async def run():
        await client.decide('{"stage":1}', "trunk0-1")
        return await client.decide('{"stage":2}', "trunk0-2")
    answer, _ = asyncio.run(run())
    assert answer == dict(submit=True) and len(sent) == 4 and sent[0] != sent[1] == sent[2] == sent[3]
    entries = list(map(json.loads, client.ledger.read_bytes().splitlines()))
    assert "untrusted" not in client.ledger.read_text()
    row, errors = registration.copy(), []
    group, = flash_ledger(label, entries, set(), [], row, errors)
    assert not group["stopped"] and row["reviewed"] == row["retries"] == row["provider_unknown"] == 2
    assert row["provider_receipts"] == 2 and {e["request_id"] for e in errors} == {"trunk0-2"}
    assert [r["review_policy"] for r in entries if r["event"] in ("catalog", "resume")] == [flash.AUTO_REVIEW] * 3
    with pytest.raises(ValueError, match="review policy"):
        flash_ledger(label, entries, set(), [], dict(scope="maven"), [])
    del next(r for r in entries if r["event"] == "resume")["review_policy"]
    with pytest.raises(ValueError, match="review policy"):
        flash_ledger(label, entries, set(), [], registration, [])


@pytest.mark.parametrize("label,scope", [("c4-rollout-tvcache", "c4"), ("maven-rollout-patr", None)])
def test_native_review_drains_four_requests_and_keeps_valid_siblings(tmp_path, monkeypatch, label, scope):
    import requests
    from evaluation.workloads.common.sampling.billing import flash_ledger

    client = flash.client(tmp_path / "trace.jsonl", label, RequestQueue(tmp_path / "queue"),
                          native=True, key="fixture-secret", scope=scope)
    sent, started = [], asyncio.Event()
    ids = [f"t{i}-1" if scope else f"g0p{i}-1" for i in range(4)]

    async def send(fn, *args, **kw):
        if fn is requests.get:
            return catalog()
        sent.append(kw["json"])
        i = len(sent)
        if i == 4:
            started.set()
            await asyncio.sleep(0)
        await started.wait()
        if i == 1:
            return response(data=native_reply(i, "adopt"))  # No suggestion for this path.
        data = native_reply(i)
        if i == 3:
            data["choices"][0]["message"]["tool_calls"] *= 2
        return response(data=data)

    async def run():
        return await asyncio.gather(*(client.decide(json.dumps({"task": name}), name) for name in ids))

    monkeypatch.setattr(client, "_http", send)
    results = asyncio.run(asyncio.wait_for(run(), timeout=2))
    assert all(answer == {"submit": True} for answer, _ in results)
    assert len(sent) == 6 and [sent.count(b) for b in sent[:4]] == [2, 1, 2, 1]
    entries = list(map(json.loads, client.ledger.read_bytes().splitlines()))
    resume, = (e for e in entries if e["event"] == "resume")
    assert resume["review_policy"] == flash.AUTO_REVIEW and resume["reservations"] == [2, 4]
    row, errors = dict(scope=scope, response_format="tool_calls"), []
    group, = flash_ledger(label, entries, set(), [], row, errors)
    assert not group["stopped"] and row["max_inflight"] == row["provider_receipts"] == 4
    assert row["reviewed"] == row["retries"] == row["provider_unknown"] == 2
    assert {e["action_issue"] for e in errors} == {"unavailable_hint", "tool_count"}
    del resume["review_policy"]
    with pytest.raises(ValueError, match="review policy"):
        flash_ledger(label, entries, set(), [], row, [])
