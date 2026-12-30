"""Check the all-or-nothing rollout gate without invoking a model or a VM."""
import asyncio
from contextlib import nullcontext
import csv
import json
import shutil

import pytest

from evaluation.archive.workloads import codex_provider as cli
from evaluation.workloads import isolation
from evaluation.workloads.common.sampling import flash
from evaluation.archive.workloads.codex_ledger import CodexFailure
from evaluation.workloads.common.graphs.portable import export_rollouts
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, PROTOCOL
from evaluation.workloads.common.graphs.rollout_inventory import (
    CODEX_REGISTRATION,
    FLASH_REGISTRATION,
    approved,
    check_binding,
    check_registration,
    register,
    registration,
)
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.common.sampling import provenance
from evaluation.workloads.common.graphs import sampling
from evaluation.workloads.tests.epcc_fixtures import mock_epcc, reply
from evaluation.workloads.tests.fixtures import Path, clean_service
from evaluation.workloads.tests.sampling.batch import codex_client, submit_batch


@pytest.fixture(autouse=True)
def isolated_receipts(monkeypatch):
    monkeypatch.setattr(isolation, "require_offline", lambda: None)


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
    from evaluation.workloads.common.sampling import collect, release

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


def test_failed_probe_keeps_separate_debit_and_blocks_all_sessions(tmp_path, monkeypatch):
    register(tmp_path, codex=True)
    probe = codex_client(tmp_path, "probe", denied=True)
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
    monkeypatch.setattr(isolation, "require_offline", reject)
    with pytest.raises(ValueError, match="isolation"):
        sampling.prepare_freeze(tmp_path)
    with pytest.raises(ValueError, match="isolation"):
        sampling.write_audit(tmp_path, tmp_path / "audit")
    assert not (tmp_path / "audit").exists()


@pytest.mark.parametrize("epcc", [False, True])
def test_failed_trace_links_unfinished_dispatch_scores_and_completed_feedback(tmp_path, monkeypatch, epcc):
    if epcc:
        answers = iter([("inspect", "ls"), ("inspect", "ls")])
        mock_epcc(monkeypatch, lambda data: ("submit", None) if data["history"] else next(answers, ("submit", None)),
                  native=True)
        old = registration(pilot="maven", batch_id="e"*32, schedule=flash.MAVEN_SCHEDULE)
        (tmp_path / FLASH_REGISTRATION).write_bytes(canonical(old))
    else:
        register(tmp_path, codex=True)
    entry = next(r for r in check_registration(tmp_path, codex=not epcc) if r["strategy"] == "rollout-patr")
    label, u = entry["graph"], tmp_path / "upstream"
    asyncio.run(submit_batch(tmp_path, entry, first_tools=True, epcc=epcc))
    folder = u / "failed" / (label + "-1")
    folder.parent.mkdir()
    (u / "sample" / label).rename(folder)
    result = json.loads((folder / "result.json").read_bytes())
    result.update(status="FAIL", failure_phase="rollout", rollout_started=True, error="AgentProviderError" if epcc else "CodexFailure")
    (folder / "result.json").write_bytes(canonical(result))
    raw = json.loads((folder / "trajectory.json").read_bytes())
    (folder / "trajectory.json").unlink()
    wave = raw["waves"].pop()
    events, records, sent = [], [], []
    for p in wave["paths"]:
        name = p["id"]
        if epcc:
            events.append(dict(kind="START", branch_id=name, event_id=str(len(events)), end_ns=len(events),
                               resolver_options="attempts:0", shell_limit=raw["limits"]["process_limit"],
                               shell_env_id=identity(raw["limits"]["shell_env"])))
        for i, op in enumerate(p["ops"]):
            kind = op["kind"]
            event = dict(branch_id=name, event_id=str(len(events)), index=i, kind=kind)
            events.append(event)
            if kind != "WAIT":
                event["before"] = {}
                sent.append(dict(event=event["event_id"], branch=name, kind=kind, command=op["command"],
                                 timeout=op["timeout"], stdin=op["stdin"]))
                if name == "g0p0":
                    if epcc:
                        p["interrupted"] = dict(event=event["event_id"], kind=kind, command=op["command"],
                                                timeout=op["timeout"], stdin=op["stdin"], shell_diagnostics=None)
                        event["interrupted_sha256"] = identity(p["interrupted"])
                    # One decision was metered but never applied before cancellation.
                    del p["ops"][i:]
                    raw["turns"][name].pop()
                    p.pop("decision", None)
                    for key in ("endings", "scores", "progress"):
                        if key in raw:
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
    if epcc:
        journal = folder / "dispatch.jsonl"
        journal.write_bytes(b"".join(canonical(d) + b"\n" for d in sent))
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
    assert row["verified"] == row["artifacts"] == 3 and not row["passed"]
    assert row["scored"] == (0 if epcc else 3)
    assert row["partial_sha256"] == identity(partial) and row["failed_events_sha256"] == identity(events)
    assert len(paths) == 4 and paths[0]["missing_tool_feedback"] == 1 and paths[0]["passed"] is None
    assert [p["tools_before_submit"] for p in paths] == [None, 1, 0, 0]
    assert paths[1]["submit_output_tokens"] == (10000 if epcc else 4) and paths[1]["artifact_present"] == 0
    if epcc:
        original = journal.read_bytes()
        assert "progress" not in raw and all(d["kind"] != "SCORE" for d in sent)
        for altered in ([d for d in sent if d["kind"] != "VERIFY"], sent + [sent[0]]):
            journal.write_bytes(b"".join(canonical(d) + b"\n" for d in altered))
            with pytest.raises(ValueError, match="unpaired failed dispatch"):
                inspect()
        journal.write_bytes(original)
        assert paths[1]["nonzero_tools"] == "1" and paths[0]["nonzero_tools"] == ""
        assert paths[0]["schedule"] == flash.MAVEN_SCHEDULE
        (folder / "failed-events.json").write_bytes(canonical(events + [dict(kind="SCORE")]))
        with pytest.raises(ValueError, match="intermediate scoring"):
            inspect()
        bad_env = [dict(events[0], shell_limit=1), *events[1:]]
        (folder / "failed-events.json").write_bytes(canonical(bad_env))
        with pytest.raises(ValueError, match="failed VM environment"):
            inspect()
        (folder / "failed-events.json").write_bytes(canonical(events))
        changed = json.loads(canonical(partial))
        changed["unfinished_wave"]["paths"][0]["parent"] = "other"
        (folder / "partial.json").write_bytes(canonical(changed))
        with pytest.raises(ValueError, match="failed frontier parents"):
            inspect()
        changed = json.loads(canonical(partial))
        changed["graph"]["turns"]["g0p0"][0]["stage"] = 2
        (folder / "partial.json").write_bytes(canonical(changed))
        with pytest.raises(ValueError, match="changed interrupted pilot request"):
            inspect()
        changed = json.loads(canonical(partial))
        dispatch = changed["unfinished_wave"]["paths"][0]["interrupted"]
        dispatch["command"] = "different command"
        (folder / "partial.json").write_bytes(canonical(changed))
        with pytest.raises(ValueError, match="changed interrupted dispatch"):
            inspect()
        modified = [dict(e, interrupted_sha256=identity(dispatch)) if "interrupted_sha256" in e else e
                    for e in events]
        (folder / "failed-events.json").write_bytes(canonical(modified))
        with pytest.raises(ValueError, match="changed failed dispatch"):
            inspect()
        (folder / "partial.json").write_bytes(canonical(partial))
        (folder / "failed-events.json").write_bytes(canonical(events))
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
        await codex_client(base, "probe").decide(cli.PROBE, "probe")
        for entry in entries:
            await submit_batch(base, entry)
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
    final_receipt = base / "cli" / entries[0]["graph"] / "1.json"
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
    rows[0]["held_tokens"] = "1"
    with manifest.open("w") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(ValueError, match="usage"):
        approved(replay)


def test_pilot_requires_explicit_registration_and_preserves_order(tmp_path):
    with pytest.raises(ValueError, match="invalid Flash pilot"):
        register(tmp_path, pilot="sqlite")
    register(tmp_path, pilot="maven")
    expected = check_registration(tmp_path)
    register(tmp_path, pilot="maven")
    assert check_registration(tmp_path) == expected
    for pilot in (None, "c4", *FORK_SCOPES):
        with pytest.raises(ValueError, match="registration changed"):
            register(tmp_path, pilot=pilot)
    (tmp_path / "upstream/sample/c4-rollout-patr").mkdir(parents=True)
    with pytest.raises(ValueError, match="unknown sample"):
        sampling.prepare_freeze(tmp_path)
    report = sampling.tables(tmp_path, report_incomplete=True)
    assert report["unexpected"] == [{"source": "sample", "count": 1}]
    assert [r["status"] for r in report["manifest"]] == ["invalid_inventory"] * 3
    for altered in (registration()[:3], expected[:-1], expected[::-1]):
        (tmp_path / FLASH_REGISTRATION).write_bytes(canonical(altered))
        with pytest.raises(ValueError, match="registration changed"):
            check_registration(tmp_path)


def test_old_native_guest_can_only_be_audited_offline(tmp_path):
    old = registration(pilot="c4", batch_id="a"*32, legacy_guest=True)
    current = registration(pilot="c4", batch_id="a"*32)
    assert all((r["vcpu"], r["memory_mib"]) == (2, 8192) for r in old)
    assert old[0]["input_digest"] != current[0]["input_digest"]
    path = tmp_path / FLASH_REGISTRATION
    path.write_bytes(canonical(old))
    assert check_registration(tmp_path) == old
    with pytest.raises(ValueError, match="offline only"):
        check_registration(tmp_path, online=True)
    path.write_bytes(canonical([current[0], *old[1:]]))
    with pytest.raises(ValueError, match="registration changed"):
        check_registration(tmp_path)


def test_pre_frontier_native_maven_can_be_audited_but_not_resumed(tmp_path):
    entries = registration(pilot="maven", batch_id="1"*32, schedule=None)
    assert all("schedule" not in row and "schedule" not in row["limits"] and row["native"] for row in entries)
    (tmp_path / FLASH_REGISTRATION).write_bytes(canonical(entries))
    assert check_registration(tmp_path) == entries
    assert all("schedule" not in row for row in sampling.tables(tmp_path)["manifest"])
    with pytest.raises(ValueError, match="offline only"):
        register(tmp_path, pilot="maven")
    with pytest.raises(ValueError, match="foreign rollout schedule"):
        check_binding(dict(schedule=flash.MAVEN_SCHEDULE), entries)


def test_original_maven_fork_registration_still_audits_as_schema(tmp_path, monkeypatch):

    options = dict(pilot="maven-fork", batch_id="c" * 32, shell_policy=flash.SHELL_POLICY)
    original = registration(**options, native=False, protocol=None)
    first_native = registration(**options, native=True, protocol=None)
    current = registration(**options)
    assert original[0]["response_format"] == "json_schema" and current[0]["response_format"] == "tool_calls"
    assert original[0]["limits"] == first_native[0]["limits"] != current[0]["limits"]
    assert len({identity(rows) for rows in (original, first_native, current)}) == 3
    for old in (original, first_native, registration(protocol=None)):
        (tmp_path / FLASH_REGISTRATION).write_bytes(canonical(old))
        assert check_registration(tmp_path) == old
        with pytest.raises(ValueError, match="offline only"):
            register(tmp_path, pilot=old[0].get("scope"))
    (tmp_path / FLASH_REGISTRATION).write_bytes(canonical(original))
    assert check_registration(tmp_path) == original
    mock_epcc(monkeypatch, lambda _: pytest.fail("unexpected decision"))
    probe = flash.client(tmp_path / "flash/probe.jsonl", "probe", RequestQueue(tmp_path / "queue"),
                         key="fixture-secret")
    asyncio.run(probe.decide(flash.PROBE, "probe"))
    report = sampling.tables(tmp_path, report_incomplete=True)
    row, = report["manifest"]
    assert row["registration_digest"] == identity(original) and row["status"] == "missing"
    assert report["probe"][0]["status"] == "verified"
    (tmp_path / FLASH_REGISTRATION).write_bytes(canonical(current))
    assert sampling.tables(tmp_path, report_incomplete=True)["probe"][0]["status"] == "invalid"
    with pytest.raises(ValueError, match="legacy native"):
        registration(native=True, protocol=None)
    with pytest.raises(ValueError, match="requires native"):
        registration(native=False)
    with pytest.raises(ValueError, match="unexpected native"):
        check_binding(dict(native=True), original)


def _reject_foreign_pilot(base, replay, rows, pilot):
    # The same task, inputs, decisions, receipts and even a fresh, valid
    # registration cannot move the sampled sessions into a different batch.
    other = base.with_name("other")
    other.mkdir()
    if "protocol" in rows[0]:
        different = registration(pilot=pilot, batch_id="7" * 32, schedule=rows[0].get("schedule"))
        (other / FLASH_REGISTRATION).write_bytes(canonical(different))
    else:
        different = registration(pilot=pilot, batch_id="7" * 32, shell_policy=flash.SHELL_POLICY, protocol=None)
        (other / FLASH_REGISTRATION).write_bytes(canonical(different))
    foreign = check_registration(other)
    assert foreign[0]["batch_id"] != rows[0]["batch_id"]
    for folder in ("flash", "upstream"):
        shutil.copytree(base / folder, other / folder)
    with pytest.raises(ValueError, match="foreign pilot"):
        sampling.prepare_freeze(other)
    with pytest.raises(ValueError, match="foreign pilot"):
        export_rollouts(other, {r["graph"]: r["sample_digest"] for r in rows})
    assert not (other / "frozen").exists()

    # Relabel the entire public manifest consistently, leaving every frozen
    # file intact. The registration inside each graph must still match.
    manifest = replay / "audit/manifest.csv"
    original = manifest.read_text()
    manifest.write_text(original.replace(rows[0]["batch_id"], foreign[0]["batch_id"])
                        .replace(rows[0]["registration_digest"], identity(foreign)))
    with pytest.raises(ValueError, match="foreign pilot"):
        approved(replay)
    manifest.write_text(original)


def _verify_legacy_projection(base, graph):
    from evaluation.workloads.runner import run

    sampling.log4j_projection(base)
    projected, = approved(base / "log4j", scope="maven-fork")
    view = run.read_graph(projected)
    assert view["base_digest"] == graph["digest"] and view["sample_digest"] == graph["sample_digest"]
    assert view["clock_profile"] == "log4j-clocks-v1" and view["digest"] != graph["digest"]
    assert run.read_graph(base / "frozen" / projected.name) == graph
    sampling.log4j_projection(base)
    (base / "log4j/audit/manifest.csv").write_bytes((base / "audit/manifest.csv").read_bytes())
    with pytest.raises(ValueError, match="comparison"):
        sampling.log4j_projection(base)


_FIRST_TOOL = {"maven-fork": "mvn -o compile", "c4-fork": "cat > compress.py <<'PY'\nprint(1)\nPY"}


def _verify_engineering_batch(base, replay, rows, path, monkeypatch):
    from evaluation.workloads.runner import run
    from evaluation.workloads.common.sampling import release
    from evaluation.workloads.common.replay import suite

    graph = run.read_graph(path)
    scope = rows[0]["scope"]
    assert graph["scope"] == scope and graph["native"] is True
    if "protocol" not in graph:
        _verify_legacy_projection(base, graph)
    root, branches = graph["waves"]
    trunk, = root["paths"]
    assert trunk["save"] == "trunk0" and [op["command"] for op in trunk["ops"]] == [_FIRST_TOOL[scope]]
    assert [(p["id"], p["parent"]) for p in branches["paths"]] == [("b0p0", "trunk0"), ("b0p1", "trunk0")]
    assert branches["release"] == ["trunk0"]
    assert rows[0]["complete"] == "1" and rows[0]["terminals"] == "2" and rows[0]["passed"] == "0"
    manifest = replay / "audit/manifest.csv"
    original = manifest.read_bytes()
    with manifest.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0])
        writer.writeheader()
        writer.writerow(dict(rows[0], complete="0"))
    with pytest.raises(ValueError, match="summary"):
        approved(replay, scope=scope)
    manifest.write_bytes(original)
    entries = check_registration(base)
    with pytest.raises(ValueError, match="missing native"):
        check_binding({k: v for k, v in graph.items() if k != "native"}, entries)
    for invalid in ("maven", "c4", "full"):
        with pytest.raises(ValueError, match="wrong rollout scope"):
            approved(replay, scope=invalid)
    with pytest.raises(ValueError, match="foreign pilot"):
        check_binding(dict(graph, scope="maven"), entries)
    with pytest.raises(ValueError, match="foreign pilot"):
        check_binding(dict(graph, limits=registration()[1]["limits"]), entries)
    for name in run.API_KEYS:
        monkeypatch.delenv(name, raising=False)
    assert run.approved_rollout(path, graph, engineering=True) == [path]
    with pytest.raises(ValueError, match="engineering"):
        run.approved_rollout(path, graph)
    with pytest.raises(ValueError, match="engineering"):
        suite.suite(replay, replay / "report")
    assert not (replay / "report").exists()
    _reject_foreign_pilot(base, replay, rows, scope)
    released = []
    monkeypatch.setattr(release, "sampling_lease", nullcontext)
    monkeypatch.setattr(release, "release_cases", lambda base, task, cases: released.extend(cases))
    release.release_completed(base, graph["task"])
    assert released == [(path.stem, base / "upstream/sample" / path.stem, entries[0]["input_digest"])]


@pytest.mark.parametrize("pilot,reasoning,protocol", [
    pytest.param(None, 9800, PROTOCOL, id="full"),
    pytest.param("maven", 0, PROTOCOL, id="maven"),
    pytest.param("c4", None, PROTOCOL, id="c4"),
    pytest.param("maven-fork", 0, PROTOCOL, id="maven-fork"),
    pytest.param("c4-fork", 0, PROTOCOL, id="c4-fork"),
    pytest.param("maven-fork", 0, None, id="legacy-maven-fork"),
    pytest.param("maven", 0, None, id="legacy-maven"),
])
def test_flash_batch_requires_matching_probe_and_all_registered_trajectories(
        tmp_path, monkeypatch, pilot, reasoning, protocol):
    from evaluation.workloads.common.sampling import collect

    base = tmp_path / "flash-batch"
    base.mkdir()
    if protocol and pilot not in FORK_SCOPES:
        old = registration(pilot=pilot, batch_id="c" * 32,
                           schedule=flash.MAVEN_SCHEDULE if pilot == "maven" else None)
        (base / FLASH_REGISTRATION).write_bytes(canonical(old))
    elif protocol:
        register(base, pilot=pilot)
    else:
        old = registration(pilot=pilot, batch_id="c" * 32, shell_policy=flash.SHELL_POLICY, protocol=None)
        (base / FLASH_REGISTRATION).write_bytes(canonical(old))
        for online in (collect.probe, collect.collect):
            with pytest.raises(ValueError, match="offline only"):
                online(base)
    entries = check_registration(base)
    native = protocol is not None or pilot == "maven-fork"
    if protocol:
        assert all((e["vcpu"], e["memory_mib"]) == (1, 4096) for e in entries)
        assert all(e["protocol"] == PROTOCOL and e["native"] is True and e["shell_policy"] == flash.SHELL_POLICY
                   and e["response_format"] == "tool_calls" for e in entries)
    if pilot:
        if pilot in FORK_SCOPES:
            entry, = entries
            assert entry["graph"] == pilot.removesuffix("-fork") + "-rollout-bpo" and entry["capacity"] == 8
            assert entry["limits"] != registration()[1]["limits"]
        else:
            assert [r["graph"] for r in entries] == [pilot + "-rollout-" + s for s in ("tvcache", "bpo", "patr")]
        assert {r["scope"] for r in entries} == {pilot}
        assert len({r["batch_id"] for r in entries}) == 1
    else:
        assert entries == registration(batch_id=entries[0]["batch_id"], schedule=None) and len(entries) == 24
        assert entries != registration() and all("scope" not in entry for entry in entries)
    assert all(r["reasoning_effort"] == "high" and r["thinking"] == "enabled"
               and not {"stages", "max_tokens", "max_usd"} & r["limits"].keys() for r in entries)
    with pytest.raises(ValueError, match="mix"):
        register(base, codex=True)
    provenance.load_asb_runtime()
    import zero_residency
    monkeypatch.setattr(zero_residency, "audit_zero_residency", lambda *args: None)
    monkeypatch.setattr(sampling, "physical_paths", lambda *args: None)
    if pilot == "c4-fork":
        execute = Path.exec
        async def run_c4(path, command, kind="TOOL"):
            result = await execute(path, command, kind)
            if kind == "TOOL":
                result["c4_scripts"] = 1
                path.path["ops"][-1]["expected"] = identity(result)
            return result
        monkeypatch.setattr(Path, "exec", run_c4)
    def make_reply(*args):
        data = reply(*args)
        data["choices"][0]["message"].pop("reasoning_content")
        if reasoning is None:
            data["usage"].pop("completion_tokens_details")
        else:
            data["usage"]["completion_tokens_details"]["reasoning_tokens"] = reasoning
        return data
    def choose(data):
        if pilot in FORK_SCOPES:
            if not data["history"]:
                return "attempt", _FIRST_TOOL[pilot]
            if len(data["history"]) == 1:
                return "inspect", "pwd"
        if protocol and pilot == "maven":
            # Exercise the whole chain from setup through runtime and final self-check.
            tools = sum("command" in item for item in data["history"])
            if tools == 0:
                return ("adopt", None) if "optional_next_command" in data else ("inspect", "ls")
            if tools == 1:
                return "prepare", "export JAVA_HOME=/opt/jdk"
            if tools == 2:
                return "attempt", _FIRST_TOOL["maven-fork"]
            if tools == 3:
                return "attempt", "java -cp classes Main"
            if tools == 4:
                return "inspect", "pwd"
        return "submit", None
    mock_epcc(monkeypatch, choose, make_reply=make_reply, native=native)

    async def sessions():
        probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(base / "queue"),
                             key="fixture-secret", native=native)
        await probe.decide(flash.NATIVE_PROBE if native else flash.PROBE, "probe")
        for entry in entries[:-1]:
            await submit_batch(base, entry, epcc=True)
    asyncio.run(sessions())
    with pytest.raises(ValueError, match="missing registered"):
        sampling.prepare_freeze(base)
    if pilot == "maven":
        with pytest.raises(ValueError, match="0/3"):
            sampling.write_audit(base, base / "gaps")
        with (base / "gaps/manifest.csv").open() as stream:
            gaps = list(csv.DictReader(stream))
        assert [r["status"] for r in gaps] == ["missing_frozen", "missing_frozen", "missing"]
    if pilot in FORK_SCOPES:
        with pytest.raises(ValueError, match="0/1"):
            sampling.write_audit(base, base / "gaps")
    assert not (base / "frozen").exists()
    asyncio.run(submit_batch(base, entries[-1], epcc=True))
    ledger = base / "flash/probe.jsonl"
    original = ledger.read_bytes()
    ledger.write_bytes(original.replace(b'"high"', b'"low"'))
    with pytest.raises(ValueError, match="catalog"):
        sampling.prepare_freeze(base)
    ledger.write_bytes(original)
    monkeypatch.setattr(collect, "sampling_lease", nullcontext)
    collect.offline(base, None)
    if pilot == "maven":
        collect.offline(base, None)  # Re-audit an existing export without re-freezing it.
    replay = tmp_path / "replay"
    shutil.copytree(base / "frozen", replay / "frozen")
    (replay / "audit").mkdir()
    manifest = replay / "audit/manifest.csv"
    shutil.copyfile(base / "audit/manifest.csv", manifest)
    paths = approved(replay, scope=pilot or "full")
    assert [p.stem for p in paths] == [r["graph"] for r in entries]
    with manifest.open() as f:
        rows = list(csv.DictReader(f))
    if pilot:
        assert {r["scope"] for r in rows} == {pilot}
        assert {r["batch_id"] for r in rows} == {entries[0]["batch_id"]}
        assert {r["registration_digest"] for r in rows} == {identity(entries)}
    if protocol:
        assert all(r["protocol"] == PROTOCOL and r["native"] == "True" and r["batch_id"] == entries[0]["batch_id"]
                   and r["shell_policy"] == flash.SHELL_POLICY for r in rows)
        original = manifest.read_bytes()
        manifest.write_bytes(original.replace(PROTOCOL.encode(), b"unknown", 1))
        with pytest.raises(ValueError, match="protocol"):
            approved(replay)
        manifest.write_bytes(original)
        if pilot == "maven":
            tv, bpo, patr = [json.loads(path.read_bytes()) for path in paths]
            assert all(op["kind"] != "WAIT" for graph in (tv, bpo, patr)
                       for segment in sampling.segments(graph) for op in segment["ops"])
            assert all(r["schedule"] == flash.MAVEN_SCHEDULE for r in rows)
            assert all(g["schedule"] == g["limits"]["schedule"] == flash.MAVEN_SCHEDULE for g in (tv, bpo, patr))
            assert tv["layout"] == "offline" and len(tv["waves"][0]["paths"][0]["traces"]) == 8
            assert len(bpo["waves"][-1]["paths"]) == 6
            assert len(patr["waves"]) == 4
            assert "progress" not in patr and all(op["kind"] != "SCORE"
                                                  for p in sampling.segments(patr) for op in p["ops"])
            with (base / "audit/sampling.csv").open() as stream:
                t, b, p = csv.DictReader(stream)
            assert int(t["assigned_paths"]) == int(t["adopted"]) == 6
            assert int(t["hints"]) == int(t["assigned_tools"]) == int(t["merged_visible"]) == 16
            assert int(b["candidates"]) == int(b["selected"]) == int(b["saves"]) == 3
            assert int(b["forks"]) == 9 and int(b["submitted"]) == 7
            assert int(p["winners"]) == int(p["saves"]) == 3 and int(p["forks"]) == 12
            assert int(p["score_ops"]) == 0 and int(p["terminals"]) == 13 and int(p["pruned"]) == 9
            assert all(row["complete"] == "1" for row in rows)
            with (base / "audit/paths.csv").open() as stream:
                details = list(csv.DictReader(stream))
            assert sorted(r["assigned_origin"] for r in details if r["assigned_origin"]) == ["t0"]*3 + ["t1"]*3
            assert [r["branch"] for r in details if r["candidate_reason"]] == bpo["selected"]
            assert [r["branch"] for r in details if r["winner_reason"]] == [w["parent"] for w in patr["winners"]]
            for row in rows:
                # The last wave may fail while earlier assignments and selections remain binding.
                raw = sampling.read(base / "upstream/sample" / row["graph"] / "trajectory.json")
                unfinished = raw["waves"].pop()
                sampling._failed_frontier(raw, unfinished)
                unfinished["paths"][0]["parent"] = "unregistered"
                with pytest.raises(ValueError, match="failed frontier parents"):
                    sampling._failed_frontier(raw, unfinished)
            assert all("scope" not in g and g["registration_digest"] == identity(entries) for g in (tv, bpo, patr))
        if pilot is None:
            # A matching graph and manifest name cannot substitute for a different full registration.
            graph = json.loads(paths[0].read_bytes())
            with pytest.raises(ValueError, match="foreign pilot"):
                check_binding(graph, registration(schedule=None))
            for key in ("protocol", "native", "registration_digest", "shell_policy"):
                with pytest.raises(ValueError):
                    check_binding({k: v for k, v in graph.items() if k != key}, entries)
    if pilot in FORK_SCOPES:
        path, = paths
        _verify_engineering_batch(base, replay, rows, path, monkeypatch)
    if pilot == "maven":
        with pytest.raises(ValueError, match="wrong rollout scope"):
            approved(replay, scope="full")
        _reject_foreign_pilot(base, replay, rows, pilot)
        extra = replay / "frozen/sqlite.input.json"
        extra.write_text("{}")
        with pytest.raises(ValueError, match="wrong frozen rollout inventory"):
            approved(replay)
        extra.unlink()
    config = flash.config(native=native)
    assert all(r["status"] == "frozen" and r["thinking"] == "enabled" and r["reasoning_effort"] == "high"
               and r["response_format"] == config["response_format"] and r["format_sha256"] == config["format_sha256"]
               and r["require_reasoning_evidence"] == "False" and "budget_tokens" not in r for r in rows)
    for row in rows:
        decisions = int(row["decisions"])
        assert int(row["provider_attempts"]) == int(row["provider_receipts"]) == decisions
        assert row["reasoning_tokens"] == ("" if reasoning is None else str(decisions * reasoning))
        assert int(row["reasoning_receipts"]) == (0 if reasoning is None else decisions)
    original = manifest.read_text()
    for value, changed in [(",high,", ",low,"), (config["format_sha256"], "0" * 64)]:
        manifest.write_text(original.replace(value, changed, 1))
        with pytest.raises(ValueError, match="summary"):
            approved(replay)
