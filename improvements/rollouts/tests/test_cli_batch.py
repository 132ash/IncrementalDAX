"""Check the all-or-nothing rollout gate without invoking a model or a VM."""
import asyncio
from contextlib import nullcontext
import csv
import json
import shutil

import pytest

from evaluation.workloads import codex_provider as cli, flash
from evaluation.workloads.codex_ledger import CodexFailure, CodexProvider
from evaluation.workloads.portable import export_rollouts
from evaluation.workloads.request_queue import RequestQueue
from evaluation.workloads.rollout import Rollout
from evaluation.workloads.rollout_inventory import (
    CODEX_REGISTRATION, approved, check_registration, register, registration,
)
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.tests.test_rollout import Engine
from improvements.llm.scripts import provenance
from improvements.rollouts.scripts import sampling
from improvements.rollouts.tests.test_sampling import clean_service


@pytest.fixture(autouse=True)
def isolated_receipts(monkeypatch):
    monkeypatch.setattr(cli, "require_offline", lambda: None)


def test_new_registration_pins_each_delivery_and_rejects_old_batches(tmp_path):
    register(tmp_path, codex=True)
    register(tmp_path, codex=True)
    path = tmp_path / CODEX_REGISTRATION
    rows = json.loads(path.read_bytes())
    assert len(rows) == len({r["graph"] for r in rows}) == 24
    assert rows == registration(codex=True) and rows[0]["task"] == "maven"
    assert all(r["provider"] == "codex-cli" and r["variant"] == "A" and r["vcpu"] == 2
               and r["memory_mib"] == 8192 and not r["allow_internet_access"]
               and r["limits"]["max_tokens"] == 20_000_000 and r["max_attempts"] == 5 for r in rows)
    with pytest.raises(ValueError, match="mix"):
        register(tmp_path)
    with pytest.raises(ValueError, match="0/24"):
        sampling.write_audit(tmp_path, tmp_path / "incomplete")
    with (tmp_path / "incomplete/manifest.csv").open() as f:
        missing = list(csv.DictReader(f))
    assert len(missing) == 24 and all(r["status"] == "missing" and not r["digest"] for r in missing)
    rows[-1]["contract"] = rows[0]["contract"]
    path.write_bytes(canonical(rows))
    with pytest.raises(ValueError, match="registration changed"):
        check_registration(tmp_path, codex=True)
    assert {r["status"] for r in sampling.tables(tmp_path, report_incomplete=True)["manifest"]} == {
        "invalid_registration"}
    path.unlink()
    (tmp_path / "upstream/costs").mkdir(parents=True)
    (tmp_path / "upstream/costs/previous.jsonl").touch()
    with pytest.raises(ValueError, match="prior attempts"):
        register(tmp_path, codex=True)


def test_initial_transport_config_only_allows_incomplete_audit(tmp_path):
    archived = cli.provider_config(archived=True)
    assert archived["cli_config_sha256"] != cli.provider_config()["cli_config_sha256"]
    rows = [dict(r, **archived) for r in registration(codex=True)]
    (tmp_path / CODEX_REGISTRATION).write_bytes(canonical(rows))
    report = sampling.tables(tmp_path, report_incomplete=True)
    assert all(r["status"] == "missing" and r["registration_digest"] == identity(rows)
               for r in report["manifest"])
    with pytest.raises(ValueError, match="registration changed"):
        register(tmp_path, codex=True)
    with pytest.raises(ValueError, match="registration changed"):
        sampling.prepare_freeze(tmp_path)
    (tmp_path / "frozen").mkdir()
    with pytest.raises(ValueError, match="not eligible"):
        cli.audit_config(tmp_path)


def test_failure_not_archived_while_handles_are_open(tmp_path, monkeypatch):
    from improvements.rollouts.scripts import collect, release

    register(tmp_path, codex=True)
    upstream = tmp_path / "upstream"
    source = upstream / "sample/maven-rollout-tvcache"
    source.mkdir(parents=True)
    receipt = dict(status="FAIL", variant="A", service_cleanup=clean_service())
    (source / "result.json").write_bytes(canonical(receipt))
    checked = []
    def busy(directory):
        checked.append(directory)
        if directory == tmp_path / "cli":
            raise ValueError("active runtime handle")
    monkeypatch.setattr(release, "idle", busy)
    with pytest.raises(ValueError, match="active runtime handle"):
        collect.archive_failure(upstream, source)
    assert checked == [upstream, tmp_path / "cli"]
    assert source.is_dir() and not (upstream / "failed").exists()
    monkeypatch.setattr(release, "idle", checked.append)
    collect.archive_failure(upstream, source)
    assert (upstream / "failed" / (source.name + "-1") / "result.json").exists()


def _client(base, label, *, denied=False, first_tools=False):
    folder = base / "cli" / label
    folder.mkdir(parents=True)
    probe = label == "probe"
    if probe:
        (base / "cli/login.sha256").write_text(identity("fixture") + "\n")

    def answer(query, name, index):
        last = json.dumps(dict(action="inspect", command="pwd") if probe else dict(action="submit", command=None))
        if first_tools and name in ("g0p0-1", "g0p1-1"):
            last = json.dumps(dict(action="inspect", command="ls"))
        stream = [dict(type="thread.started", thread_id=label + name), dict(type="turn.started"),
                  dict(type="item.completed", item=dict(type="agent_message", text=last)),
                  dict(type="turn.completed", usage=dict(input_tokens=16, cached_input_tokens=8, output_tokens=4))]
        receipt = dict(login=identity("fixture"), config=cli.provider_config(), graph=label, index=index,
                       request_id=name, prompt_sha256=identity(query), stderr="", last=last, exit_code=0,
                       stdout="".join(json.dumps(e) + "\n" for e in stream))
        if denied:
            receipt.update(stdout="", exit_code=1, last="", stderr="quota exhausted")
        (folder / f"{index}.json").write_bytes(canonical(receipt) + b"\n")
        return cli.parse(receipt)

    ledger = base / ("cli" if probe else "upstream/costs") / (label + ".jsonl")
    return CodexProvider(ledger, label, cfg=cli.provider_config(), queue=RequestQueue(base / "queue"), invoke=answer)


def test_failed_probe_keeps_separate_debit_and_blocks_all_sessions(tmp_path, monkeypatch):
    register(tmp_path, codex=True)
    probe = _client(tmp_path, "probe", denied=True)
    with pytest.raises(CodexFailure, match="quota"):
        asyncio.run(probe.decide(cli.PROBE, "probe"))
    report = sampling.tables(tmp_path, report_incomplete=True)
    row, = report["probe"]
    assert row["status"] == "invalid" and row["held_tokens"] == cli.provider_config()["reserve_tokens"]
    assert row["estimated_usd"] is row["underlying_requests"] is None
    assert len(report["manifest"]) == 24 and all(r["status"] == "missing" for r in report["manifest"])
    assert report["queue_errors"][0]["reason"] == "quota"
    def reject():
        raise ValueError("no isolation")
    monkeypatch.setattr(cli, "require_offline", reject)
    with pytest.raises(ValueError, match="isolation"):
        sampling.prepare_freeze(tmp_path)
    with pytest.raises(ValueError, match="isolation"):
        sampling.write_audit(tmp_path, tmp_path / "audit")
    assert not (tmp_path / "audit").exists()


async def _submit(base, entry, *, first_tools=False, epcc=False):
    label = entry["graph"]
    folder = base / "upstream/sample" / label
    folder.mkdir(parents=True)
    if epcc:
        client = flash.client(base / "upstream/costs" / (label + ".jsonl"), label,
                              RequestQueue(base / "queue"), key="fixture-secret")
    else:
        client = _client(base, label, first_tools=first_tools)
    engine = Engine(entry["strategy"], task=entry["task"])
    raw = engine.graph
    raw.update(origin=flash.ORIGIN if epcc else "codex-cli")
    await Rollout(raw, client)(engine)
    for path in sampling.segments(raw):
        artifact = next(op for op in path["ops"] if op["kind"] == "ARTIFACT")
        artifact["feedback"]["stdout"] = "ABSENT\n"
        artifact["expected"] = identity(artifact["feedback"])
    raw["digest"] = graph_id(raw)
    result = dict(status="PASS", variant="A", backend="agentenv-upstream", build_id=provenance.rollout.BUILDS["A"],
                  graph_id=raw["digest"], wait="recorded", input_digest=raw["input"]["input_digest"],
                  image=raw["input"]["spec"]["image"], fair=True, effective=dict(allow_internet_access=False),
                  memory_mib=8192, prepared_cache_verified=True, image_cache_reused=True, guest_cache_policy="natural",
                  service_cleanup=clean_service(), elapsed_ns=1000,
                  evidence=dict(vms=[dict(vcpu=2, memory_mib=8192) for _ in raw["turns"]]))
    for name, data in (("trajectory", raw), ("result", result), ("request", dict(workload=raw["input"]))):
        (folder / (name + ".json")).write_bytes(canonical(data) + b"\n")


@pytest.mark.parametrize("epcc", [False, True])
def test_failed_trace_links_unfinished_dispatch_scores_and_completed_feedback(tmp_path, monkeypatch, epcc):
    if epcc:
        from evaluation.workloads.tests.test_flash import mock_epcc
        answers = iter([("inspect", "ls"), ("inspect", "ls")])
        mock_epcc(monkeypatch, lambda data: ("submit", None) if data["history"] else next(answers, ("submit", None)))
    entry = next(r for r in registration(codex=not epcc, flash=epcc) if r["strategy"] == "rollout-patr")
    label, u = entry["graph"], tmp_path / "upstream"
    asyncio.run(_submit(tmp_path, entry, first_tools=True, epcc=epcc))
    folder = u / "failed" / (label + "-1")
    folder.parent.mkdir()
    (u / "sample" / label).rename(folder)
    result = json.loads((folder / "result.json").read_bytes())
    result.update(status="FAIL", failure_phase="rollout", rollout_started=True, error="AgentProviderError" if epcc else "CodexFailure")
    (folder / "result.json").write_bytes(canonical(result))
    raw = json.loads((folder / "trajectory.json").read_bytes())
    (folder / "trajectory.json").unlink()
    wave = raw["waves"].pop()
    events, records = [], []
    for p in wave["paths"]:
        name = p["id"]
        for i, op in enumerate(p["ops"]):
            kind = op["kind"]
            event = dict(branch_id=name, event_id=str(len(events)), index=i, kind=kind)
            events.append(event)
            if kind != "WAIT":
                event["before"] = {}
                if name == "g0p0":
                    # One decision was metered but never applied before cancellation.
                    del p["ops"][i:]
                    raw["turns"][name].pop()
                    for key in ("endings", "scores", "progress"):
                        raw[key].pop(name)
                    break
                records.append(dict(branch=name, event=event["event_id"], command=op["command"],
                                    actual=op["feedback"], expected=None))
                event.update(feedback_id=op["expected"], exit_code=op["feedback"]["exit_code"])
                if kind in ("SCORE", "VERIFY"):
                    event.update(passed=0)
            event["end_ns"] = len(events)
    partial = dict(graph=raw, unfinished_wave=wave)
    (folder / "partial.json").write_bytes(canonical(partial))
    (folder / "failed-events.json").write_bytes(canonical(events))
    paths = []
    def inspect():
        (folder / "feedback.jsonl").write_bytes(b"".join(canonical(r) + b"\n" for r in records))
        group = dict(start=1, decision_format=flash.FORMAT) if epcc else dict(start=0, cli_calls=6)
        row, = sampling.failed_rows(tmp_path, label, False, [group], paths=paths)
        return row
    row = inspect()
    assert row["partial_paths"] == 4 and row["observed_paths"] == 3 and row["unapplied_decisions"] == 1
    assert row["dispatched_tools"] == 2 and row["missing_tool_feedback"] == 1
    assert row["completed_tools"] == row["failed_tools"] == 1
    assert row["scored"] == row["verified"] == row["artifacts"] == 3 and not row["passed"]
    assert row["partial_sha256"] == identity(partial) and row["failed_events_sha256"] == identity(events)
    assert len(paths) == 4 and paths[0]["missing_tool_feedback"] == 1 and paths[0]["passed"] is None
    assert [p["tools_before_submit"] for p in paths] == [None, 1, 0, 0]
    assert paths[1]["submit_output_tokens"] == (10000 if epcc else 4) and paths[1]["artifact_present"] == 0
    records[0]["actual"]["shell_state_id"] = "b" * 64
    with pytest.raises(ValueError, match="changed failed feedback"):
        inspect()
    records.pop(0)
    with pytest.raises(ValueError, match="missing completed VM feedback"):
        inspect()


def test_no_compilation_until_last_session_passes_and_no_private_replay_dependency(tmp_path, monkeypatch):
    base = tmp_path / "batch"
    base.mkdir()
    register(base, codex=True)
    entries = registration(codex=True)
    provenance.load_asb_runtime()
    import zero_residency
    monkeypatch.setattr(zero_residency, "audit_zero_residency", lambda *args: None)
    monkeypatch.setattr(sampling, "physical_paths", lambda *args: None)
    async def sessions():
        await _client(base, "probe").decide(cli.PROBE, "probe")
        for entry in entries:
            await _submit(base, entry)
    asyncio.run(sessions())
    last = base / "upstream/sample" / entries[-1]["graph"] / "result.json"
    original = last.read_bytes()
    broken = json.loads(original)
    broken["evidence"]["vms"][0]["vcpu"] = 1
    last.write_bytes(canonical(broken))
    # Simulate a partial export. Neither the report nor the freeze gate may
    # attempt even the first graph while another VM's provenance is broken.
    (base / "frozen").mkdir()
    stray = base / "frozen" / (entries[0]["graph"] + ".json")
    stray.write_text("{}")
    with monkeypatch.context() as m:
        m.setattr(provenance, "portable", lambda _: pytest.fail("premature compilation"))
        with pytest.raises(ValueError, match="trajectory or VM"):
            sampling.prepare_freeze(base)
        rows = sampling.tables(base, report_incomplete=True)["manifest"]
        assert len(rows) == 24 and rows[-1]["status"] == "invalid_sample_or_export"
        assert all(r["status"] == "blocked_batch" and not r["digest"] for r in rows[:-1])
    stray.unlink()
    last.write_bytes(original)
    final_receipt = base / "cli" / entries[-1]["graph"] / "1.json"
    original = final_receipt.read_bytes()
    final_receipt.write_bytes(canonical(dict(json.loads(original), last="{}")))
    with pytest.raises(ValueError, match="final message"):
        sampling.prepare_freeze(base)
    final_receipt.write_bytes(original)
    verified = sampling.prepare_freeze(base)
    assert list(verified) == [e["graph"] for e in entries]
    export_rollouts(base, verified)
    sampling.write_audit(base, base / "audit")
    recomputed = sampling.tables(base)["manifest"]
    sampling.verify_manifest(base, recomputed)
    recomputed[0]["queued_ns"] += 1
    with pytest.raises(ValueError, match="differs"):
        sampling.verify_manifest(base, recomputed)
    with (base / "audit/probe.csv").open() as f:
        probe, = csv.DictReader(f)
    assert probe["status"] == "verified" and probe["cli_calls"] == "1" and probe["budget_tokens"] == "20"
    with (base / "audit/paths.csv").open() as f:
        paths = list(csv.DictReader(f))
    assert len(paths) == 8 * (8 + 1 + 4)
    assert all(p["tools_before_submit"] == p["artifact_present"] == p["passed"] == "0" for p in paths)
    replay = tmp_path / "replay"
    shutil.copytree(base / "frozen", replay / "frozen")
    (replay / "audit").mkdir()
    manifest = replay / "audit/manifest.csv"
    shutil.copyfile(base / "audit/manifest.csv", manifest)
    assert len(approved(replay)) == 24
    with manifest.open() as f:
        rows = list(csv.DictReader(f))
    assert all(r["estimated_usd"] == r["underlying_requests"] == "" and int(r["budget_tokens"]) ==
               20 * int(r["cli_calls"]) for r in rows)
    rows[-1]["held_tokens"] = "1"
    with manifest.open("w") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(ValueError, match="usage"):
        approved(replay)


def test_flash_batch_requires_matching_probe_and_all_24_trajectories(tmp_path, monkeypatch):
    from evaluation.workloads.tests.test_flash import mock_epcc
    from improvements.rollouts.scripts import collect

    base = tmp_path / "flash-batch"
    base.mkdir()
    register(base)
    entries = registration()
    assert entries == registration(flash=True)
    assert all(r["reasoning_effort"] == "high" and r["thinking"] == "enabled"
               and not {"stages", "max_tokens", "max_usd"} & r["limits"].keys() for r in entries)
    with pytest.raises(ValueError, match="mix"):
        register(base, codex=True)
    provenance.load_asb_runtime()
    import zero_residency
    monkeypatch.setattr(zero_residency, "audit_zero_residency", lambda *args: None)
    monkeypatch.setattr(sampling, "physical_paths", lambda *args: None)
    mock_epcc(monkeypatch, lambda data: ("submit", None))

    async def sessions():
        probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(base / "queue"), key="fixture-secret")
        await probe.decide(flash.PROBE, "probe")
        for entry in entries[:-1]:
            await _submit(base, entry, epcc=True)
    asyncio.run(sessions())
    with pytest.raises(ValueError, match="missing registered"):
        sampling.prepare_freeze(base)
    assert not (base / "frozen").exists()
    asyncio.run(_submit(base, entries[-1], epcc=True))
    ledger = base / "flash/probe.jsonl"
    original = ledger.read_bytes()
    ledger.write_bytes(original.replace(b'"high"', b'"low"'))
    with pytest.raises(ValueError, match="catalog"):
        sampling.prepare_freeze(base)
    ledger.write_bytes(original)
    monkeypatch.setattr(collect, "sampling_lease", nullcontext)
    collect.offline(base, None)
    collect.offline(base, None)
    replay = tmp_path / "replay"
    shutil.copytree(base / "frozen", replay / "frozen")
    (replay / "audit").mkdir()
    manifest = replay / "audit/manifest.csv"
    shutil.copyfile(base / "audit/manifest.csv", manifest)
    assert len(approved(replay)) == 24
    with manifest.open() as f:
        rows = list(csv.DictReader(f))
    assert all(r["status"] == "frozen" and r["thinking"] == "enabled" and r["reasoning_effort"] == "high"
               and int(r["reasoning_tokens"]) > 0 and "budget_tokens" not in r for r in rows)
    manifest.write_text(manifest.read_text().replace(",high,", ",low,", 1))
    with pytest.raises(ValueError, match="summary"):
        approved(replay)
