"""Offline AgentENV replays use the sampled backend and the same registered four-way BPO."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from evaluation.workloads.runner import audit, run
from evaluation.workloads.runner.backends import BATCHED_REPORT_BUILD, BRANCH_VARIANTS, UPSTREAM, get_profile
from evaluation.workloads.runner.engine import PathRun
from evaluation.workloads.runner.events import canonical
from evaluation.workloads.runner.evidence import BUILDS
from evaluation.workloads.tasks.pdf import loopback


def cell(tmp_path, monkeypatch, arm):
    from evaluation.workloads.common.replay import asi

    base = tmp_path / "batch"
    graph = dict(task="pdf", strategy="rollout-bpo", schedule=run.flash.DESIGNED,
                 capacity=4, waves=[dict(paths=[{} for _ in range(4)])])
    source = tmp_path / "frozen/pdf-rollout-bpo.json"
    batch = base / (source.stem + "-r1-" + ("I" if arm == "C" else arm))
    batch.mkdir(parents=True)
    (base / "asi.json").write_bytes(b"{}")
    target = batch / "target.json"
    config = dict(replay_vcpus=1, replay_guest_mib=4096, optimization_build="opt19-next")
    if arm != "A":
        config.update(optimization_build=BATCHED_REPORT_BUILD, guest_expedited=True, ram_lower="buffered")
    target.write_bytes(canonical(config))
    argv = [str(target), "pdf", str(batch / "replay" / source.stem / arm), "--arm", arm,
            "--replay", str(source), "--wait", "zero", "--cap", "12"]
    if arm == "C":
        argv.extend(["--handoff", "indexed"])
    monkeypatch.setattr(run, "read_graph", lambda path: graph)
    monkeypatch.setattr(run, "approved_rollout", Mock(return_value=[source]))
    monkeypatch.setattr(asi, "authorize", Mock())
    monkeypatch.setattr(run, "ready", AsyncMock(side_effect=InterruptedError("before VM setup")))
    return run.parse_args(argv), graph, asi.authorize


@pytest.mark.parametrize("arm", ["A", "S", "C"])
def test_registered_asi_replays_use_the_audited_inventory(tmp_path, monkeypatch, arm):
    args, graph, authorize = cell(tmp_path, monkeypatch, arm)
    with pytest.raises(InterruptedError, match="before VM setup"):
        asyncio.run(run.execute(args))
    run.approved_rollout.assert_called_once_with(args.replay, graph, engineering=arm == "S")
    authorize.assert_called_once_with(args, graph)
    run.ready.assert_awaited_once_with(args.target, "pdf", arm, version_trace=False, replay=True, rollout=False)


@pytest.mark.parametrize("arm, change", [
    ("S", dict(clear_cache=True)), ("A", dict(wait="recorded")), ("A", dict(cap=8)),
    ("A", dict(reclaim=True)), ("C", dict(handoff=None)), ("C", dict(trace_fork=True)),
])
def test_bad_asi_options_stop_before_authorization(tmp_path, monkeypatch, arm, change):
    args, _, authorize = cell(tmp_path, monkeypatch, arm)
    vars(args).update(change)
    with pytest.raises(ValueError):
        asyncio.run(run.execute(args))
    authorize.assert_not_called()
    run.ready.assert_not_awaited()


@pytest.mark.parametrize("arm", ["A", "S", "C"])
def test_raised_cap_only_applies_to_registered_upstream_retest(tmp_path, monkeypatch, arm):
    args, _, authorize = cell(tmp_path, monkeypatch, arm)
    args.cap = 32
    with pytest.raises(ValueError, match="budget"):
        asyncio.run(run.execute(args))
    (args.target.parent.parent / "limited-source.json").write_text('"previous"')
    if arm != "A":
        with pytest.raises(ValueError, match="only AgentENV"):
            asyncio.run(run.execute(args))
        authorize.assert_not_called()
        return
    with pytest.raises(InterruptedError, match="before VM setup"):
        asyncio.run(run.execute(args))
    assert args.cap == 32
    authorize.assert_called_once()


def test_upstream_cannot_run_foreign_graphs_or_integrated_guests(tmp_path, monkeypatch):
    args, graph, authorize = cell(tmp_path, monkeypatch, "A")
    graph["strategy"] = "bpo"
    with pytest.raises(ValueError, match="registered BPO"):
        asyncio.run(run.execute(args))
    graph["strategy"] = "rollout-bpo"
    args.target.write_bytes(canonical(dict(replay_vcpus=1, replay_guest_mib=4096,
                                           optimization_build=BATCHED_REPORT_BUILD, guest_expedited=True)))
    with pytest.raises(ValueError, match="upstream AgentENV target"):
        asyncio.run(run.execute(args))
    authorize.assert_not_called()
    run.ready.assert_not_awaited()


def test_upstream_requires_registration_and_pinned_build(tmp_path, monkeypatch):
    args, _, authorize = cell(tmp_path, monkeypatch, "A")
    run.ready.side_effect = None
    run.ready.return_value = {}, dict(backend=UPSTREAM, build_id="other"), {}
    with pytest.raises(ValueError, match="different upstream AgentENV build"):
        asyncio.run(run.execute(args))
    (args.target.parent.parent / "asi.json").unlink()
    with pytest.raises(ValueError, match="wrong BPO comparison build"):
        asyncio.run(run.execute(args))
    authorize.assert_called_once()
    run.ready.assert_awaited_once()
    assert not args.out.exists()


@pytest.mark.parametrize("arm", ["A", "S", "C"])
def test_pdf_uses_native_upstream_hosts_and_never_clears_cache(arm):
    target = dict(backend=BRANCH_VARIANTS[arm],
                  optimization_build="opt19-next" if arm == "A" else BATCHED_REPORT_BUILD)
    backend = SimpleNamespace(session=SimpleNamespace(target=target), sandbox_ids={"sid": "vm"},
                              create=AsyncMock(return_value="sid"), command=AsyncMock(return_value={"stdout": "N"}))
    graph = dict(task="pdf", digest=loopback.GRAPH, digests_only=True, protocol="shell",
                 strategy="rollout-bpo", schedule=run.flash.DESIGNED)
    engine = SimpleNamespace(backend=backend, graph=graph, work=dict(bootstrap=["original"]), probe=None,
                             rows=[], replay=True, switches={}, now=lambda: 1, checks=Mock())
    asyncio.run(PathRun(engine, dict(id="root", parent=None)).start())
    work, = backend.create.await_args.args
    assert work["env"]["RES_OPTIONS"] == "attempts:0"
    assert work["bootstrap"] == (["original"] if arm == "A" else ["original", loopback.INSTALL])
    assert engine.rows[0].get("empty_hosts_sha256") == (None if arm == "A" else loopback.DIGEST)
    if arm == "S":
        backend.command.assert_awaited_once()
        assert backend.command.await_args.args[-1].startswith("echo N > /sys/module/native_cache/parameters/clear_cache")
    else:
        backend.command.assert_not_awaited()


def test_upstream_proof_rejects_network_or_integrated_storage():
    profile = get_profile(UPSTREAM, fair=True)
    effective = dict(storage_mode="overlaybd", broker=False, allow_internet_access=False)
    services = {"server": dict(env={}), "uvm-ublk-daemon": dict(root_io_engine=2, upper_direct_io=True)}
    evidence = dict(services=services, vms=[dict(backing="overlaybd", broker=False)])
    receipt = dict(build_id=BUILDS["A"], build_flavor="upstream", backend=UPSTREAM, variant="A",
                   requested=dict(profile, allow_internet_access=False), effective=effective, evidence=evidence,
                   switches={}, reclaim=False, events=[dict(kind="SNAPSHOT")], guest_capabilities=[{}])
    audit.check_upstream_bpo(receipt)
    for change in (dict(build_id="other"), dict(effective=dict(effective, allow_internet_access=True)),
                   dict(effective=dict(effective, broker=True)), dict(switches=dict(clear_cache="Y")),
                   dict(events=[dict(kind="SNAPSHOT", dax={})]), dict(guest_capabilities=[dict(native_cache={})])):
        with pytest.raises(ValueError):
            audit.check_upstream_bpo(dict(receipt, **change))


def test_xarray_pipeline_only_accepts_both_complete_registered_observations(tmp_path, monkeypatch):
    from evaluation.workloads.common.replay.replay import verify_operation
    from evaluation.workloads.runner import evidence, metrics
    from evaluation.workloads.runner.engine import graph_id
    from evaluation.workloads.runner.events import identity
    from evaluation.workloads.tasks.xarray import pipeline
    from evaluation.workloads.tests.fixtures import response

    label = "xarrayclean-rollout-bpo"
    batch = tmp_path / (label + "-r1-A")
    folder = batch / "replay" / label / "A"
    folder.mkdir(parents=True)
    original = response("lines\n", exit_code=141)
    other = response("lines\n--- style config ---\n", exit_code=2)
    op = dict(kind="TOOL", command="inspect", status=141, expected=identity(original))
    path = dict(id="b0p2", parent=None, ops=[dict(kind="WAIT")] * 3 + [op], save=None)
    graph = dict(task="xarrayclean", strategy="rollout-bpo", protocol=run.flash.PROTOCOL,
                 schedule=run.flash.DESIGNED, digests_only=True, waves=[dict(paths=[path], release=[])])
    graph["digest"] = graph_id(graph)
    policy = dict(pipeline.POLICY, command_sha256=identity(op["command"]), op_sha256=identity(op),
                  observations=[dict(status=v["exit_code"], feedback=identity(v)) for v in (original, other)])
    monkeypatch.setattr(pipeline, "REVISED", graph["digest"])
    monkeypatch.setattr(pipeline, "POLICY", policy)

    def event(n, kind, **fields):
        return dict(start_ns=n, end_ns=n+1, elapsed_ns=1, index=n-1, event_id=f"e{n}", branch_id=path["id"],
                    kind=kind, sandbox_id="vm", **fields)

    disk = dict(diskseq=1, read_sectors=0, write_sectors=0)
    row = event(4, "TOOL", exit_code=2, before=disk, after=disk)
    verify_operation(folder, graph, op, original, dict(row, exit_code=141))
    lock = tmp_path / "asi.json"
    marker = dict(task=graph["task"], digest=graph["digest"])
    lock.write_bytes(canonical(marker) + b"\n")
    with pytest.raises(ValueError, match="first divergence"):
        verify_operation(folder, graph, op, other, row.copy())
    lock.write_bytes(canonical(dict(marker, inspection=policy)) + b"\n")
    verify_operation(folder, graph, op, other, row)
    assert row["feedback_id"] == row["raw_feedback_id"] == identity(other)
    assert row["exit_code"] == 2 and graph_id(graph) == graph["digest"]
    for bad_graph, bad_op, view, event_row in (
        (dict(graph, digest="changed"), op, other, row),
        (graph, dict(op, command="other"), other, row),
        (graph, op, other, dict(row, index=4)),
        (graph, op, other, dict(row, branch_id="b0p3")),
        (graph, op, dict(other, stdout=other["stdout"] + "x"), row),
        (graph, op, dict(other, exit_code=141), dict(row, exit_code=141)),
        (graph, op, dict(original, exit_code=2), row),
    ):
        with pytest.raises(ValueError, match="first divergence"):
            verify_operation(folder, bad_graph, bad_op, view, event_row.copy())

    events = [event(0, "START", resolver_options="attempts:0"), *(event(n, "WAIT") for n in (1, 2, 3)),
              row, event(5, "RETIRE")]
    vm = dict(sandbox_id="vm", diskseq=1, root_sources=[dict(role="upper", device=1, inode=2)])
    receipt = dict(events=events, elapsed_ns=6, runtime=str(batch / "runtime" / UPSTREAM / "run"),
                   variant="A", backend=UPSTREAM, peak_snapshots=0, evidence=dict(vms=[vm]))
    log = folder / "feedback.jsonl"
    record = dict(command=op["command"], branch=path["id"], event=row["event_id"], actual=other)
    log.write_bytes(canonical(record) + b"\n")
    evidence.paths(folder, graph, receipt)
    mismatched = dict(row, exit_code=141, feedback_id=identity(original))
    with pytest.raises(ValueError, match="inspection feedback"):
        metrics.verify_events(graph, dict(receipt, events=[*events[:-2], mismatched, events[-1]]))
    log.write_bytes(canonical(dict(record, actual=original)) + b"\n")
    with pytest.raises(ValueError, match="replay evidence"):
        evidence.paths(folder, graph, receipt)
    lock.unlink()
    with pytest.raises(ValueError, match="off-graph"):
        metrics.verify_events(graph, receipt)
