"""Stage ordering, batch resume and integration with the live client's ledger format."""
import asyncio
from contextlib import nullcontext
import json
import subprocess
from types import SimpleNamespace

import pytest

from evaluation.workloads import codex_provider, flash
from evaluation.workloads.agent_provider import AgentProvider
from evaluation.workloads.portable import export
from evaluation.workloads.request_queue import RequestQueue
from evaluation.workloads.rollout_inventory import check_registration, register, registration
from evaluation.workloads.runner import run
from evaluation.workloads.runner.backends import CLEAR_BUILD
from improvements.rollouts.scripts import collect
from improvements.rollouts.scripts.billing import reconcile
from evaluation.workloads.tests.test_agent_queue import answer, response


def batch(base, monkeypatch):
    from evaluation.workloads.tests.test_flash import mock_epcc
    for key in run.API_KEYS:
        monkeypatch.delenv(key, raising=False)
    register(base, flash=True)
    mock_epcc(monkeypatch, lambda data: pytest.fail("unexpected decision"))
    probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(base / "queue"), key="fixture-secret")
    asyncio.run(probe.decide(flash.PROBE, "probe"))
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


def test_gate_precedes_preparation_and_any_export(tmp_path, monkeypatch):
    upstream = batch(tmp_path, monkeypatch)
    monkeypatch.setattr(collect, "sampling_lease", nullcontext)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("launched a subprocess"))
    with pytest.raises(ValueError, match="missing EPCC credential"):
        collect.collect(tmp_path)
    with pytest.raises(ValueError, match="isolated"):
        collect.offline(tmp_path, None)
    monkeypatch.setattr(codex_provider, "require_offline", lambda: None)
    with pytest.raises(ValueError, match="0/24"):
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
    from improvements.rollouts.tests.test_sampling import clean_service
    from improvements.rollouts.scripts import release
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
    assert attempted == [r["graph"] for r in registration(flash=True)[:3]]
    assert (upstream / "failed" / (attempted[-1] + "-1") / "result.json").exists()
    assert len(list((upstream / "sample").iterdir())) == 2
    assert not (tmp_path / "frozen").exists()


def test_disallow_legacy_trace_with_clear_installation(tmp_path, monkeypatch):
    path = tmp_path / "target.json"
    path.write_text(json.dumps(dict(optimization_build=CLEAR_BUILD)))
    args = SimpleNamespace(replay=True, target=path, task="maven", clear_cache=False)
    monkeypatch.setattr(run, "read_graph", lambda path: dict(task=args.task, strategy="branch-bpo"))
    with pytest.raises(ValueError, match="audited rollout"):
        asyncio.run(run.execute(args))


def test_recompute_real_client_journal_with_a_retry(tmp_path, monkeypatch):
    import requests
    from evaluation.workloads import agent_provider as api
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


@pytest.mark.parametrize("epcc", [False, True])
def test_release_only_complete_unreferenced_task_layers(tmp_path, monkeypatch, epcc):
    from improvements.rollouts.scripts import release
    from improvements.rollouts.tests.test_sampling import clean_service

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
    for i, row in enumerate(registration(codex=not epcc, flash=epcc)[:3]):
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
        (folder / "trajectory.json").write_text('{"digest":"test"}')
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
    import requests
    from evaluation.workloads import agent_provider as api
    from evaluation.workloads.tests.test_flash import reply
    from improvements.rollouts.scripts.billing import flash_ledger

    catalog = response(data=dict(success=True, group_ratio={"default": 1}, data=[dict(
        model_name=api.BRANCH_MODEL, billing_mode="tiered_expr", billing_expr=api.BRANCH_PRICING[api.BRANCH_MODEL],
        enable_groups=["default"])]))
    final = reply(1, "inspect", "pwd")
    final["reasoning_effort"] = "high"
    replies = iter([catalog, response(429, after=0), response(data=final)])
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: next(replies))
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
    entries[2]["body_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="changed retry"):
        flash_ledger("probe", entries, set(), [], {}, [])
