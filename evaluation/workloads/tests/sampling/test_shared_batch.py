"""One registered task through the production scheduler, billing, freeze and private-free approval."""
import asyncio
from collections import Counter
from contextlib import nullcontext
import csv
import json
import shutil

import pytest

from evaluation.workloads import isolation
from evaluation.workloads.common.graphs import sampling
from evaluation.workloads.common.graphs.rollout_inventory import approved, check_registration, register
from evaluation.workloads.common.replay import suite
from evaluation.workloads.common.sampling import collect, flash, provenance, shared
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.runner.engine import Engine, graph_id
from evaluation.workloads.tasks.c4.frontier import empty_evidence
from evaluation.workloads.tests.epcc_fixtures import mock_epcc
from evaluation.workloads.tests.fixtures import Engine as VirtualVMs, Path
from evaluation.workloads.tests.sampling.batch import submit_batch


@pytest.mark.parametrize("task, supplement", [("c4", False), ("maven", True)])
def test_reused_decisions_are_audited_once_and_only_four_leaves_replay(tmp_path, monkeypatch, task, supplement):
    base = tmp_path / "private"
    base.mkdir()
    register(base, pilot=task)
    entries = check_registration(base, online=True)
    assert [r["strategy"] for r in entries] == [shared.BPO, shared.PATR, shared.TV]
    assert all((r["capacity"], r["vcpu"], r["memory_mib"]) == (4, 1, 4096) for r in entries)
    monkeypatch.setattr(isolation, "require_offline", lambda: None)
    monkeypatch.setattr(collect, "sampling_lease", nullcontext)
    provenance.load_asb_runtime()
    import zero_residency
    monkeypatch.setattr(zero_residency, "audit_zero_residency", lambda *args: None)
    monkeypatch.setattr(sampling, "physical_paths", lambda *args: None)
    pack = "python3 compress.py /app/c4_sample /app/pack"
    restore = "python3 decompress.py /app/pack"
    execute = Path.exec

    async def respond(path, command, kind="TOOL"):
        result = await execute(path, command, kind)
        if task == "c4" and kind == "TOOL":
            evidence = empty_evidence()
            if command == pack:
                evidence.update(pack="ok", layout=dict(files=1, bytes=128, max_entries=1, max_bytes=128))
            evidence.update(shards=command in (pack, "python3 repair.py", "python3 fix.py", "python3 compare.py"),
                            decoder=command in ("python3 repair.py", "python3 fix.py"), restore=command == restore)
            result.update(c4_frontier=evidence)
            path.path["ops"][-1]["expected"] = identity(result)
        return result

    calls = Counter()
    def choose(data):
        n = len(data["history"])
        calls[n] += 1
        if flash.BRANCH_NOTE in data["feedback_rules"]:
            assert supplement and n in (1, 2)
            return "inspect", "du -sh /app"
        if n == 1 and not supplement and calls[n] == 2:
            return "inspect", "stat /app"
        # This fourth source submits without reaching a save point, so PaTR
        # keeps its distinct early split instead of pruning it at P0.
        if n >= 2 and data["history"][1]["command"] == "stat /app":
            return ("attempt", "python3 analyze.py") if n == 2 else ("submit", None)
        cmds = ["pwd", "find /app", "export JAVA_HOME=/opt/jdk",
                pack if task == "c4" else "mvn -o compile",
                ("python3 repair.py" if task == "c4" else "python3 inspect_jar.py"),
                (restore if task == "c4" else "python3 check.py"), "stat /app/report"]
        if n == 4 and calls[n] == 2:
            return "attempt", "python3 fix.py" if task == "c4" else "python3 inspect_classes.py"
        if n == 5 and calls[n] == 3:
            return "attempt", "python3 compare.py"
        if n == len(cmds):
            return "submit", None
        return ("inspect" if n < 2 or n == 6 else "prepare" if n == 2 else "attempt"), cmds[n]

    monkeypatch.setattr(Path, "exec", respond)
    mock_epcc(monkeypatch, choose, native=True)
    async def run():
        probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(base / "queue"),
                             key="fixture-secret", native=True)
        await probe.decide(flash.NATIVE_PROBE, "probe")
        for entry in entries:
            await submit_batch(base, entry, epcc=True)
    asyncio.run(run())
    collect.offline(base, None)
    public = tmp_path / "public"
    for name in ("frozen", "audit"):
        shutil.copytree(base / name, public / name)
    plan, current = suite.plan(public, scope=task)
    assert current and len(plan) == 3 and all(v["solo_paths"] == 0 for v in plan.values())
    files = list(plan)
    bpo, patr, tv = [json.loads(p.read_bytes()) for p in files]

    # Use the production playback loop, with in-memory VMs recording every
    # operation and checking that parents stay available through their last fork.
    async def check_replay(graph):
        vm = VirtualVMs(graph["strategy"], task=task)
        vm.graph, vm.wait, vm.probe = graph, "zero", None
        held, played = set(), []

        async def close(paths, saves, release):
            assert all(not p.parent or p.parent in held for p in paths)
            assert set(release) <= held
            held.difference_update(release)
            held.update(saves)
            played.extend((p.name, p.path["ops"]) for p in paths)

        vm.close_wave = close
        await Engine.playback(vm)
        assert not held and played == [(p["id"], p["ops"]) for p in sampling.segments(graph)]
    for graph in (bpo, patr, tv):
        asyncio.run(check_replay(graph))
    assert len(bpo["selected"]) == (2 if task == "c4" else 1)
    assert len(bpo["waves"][-1]["paths"]) == 4
    assert all(len(w["paths"]) == 4 for w in patr["waves"])
    assert patr["donors"] == {shared.BPO: bpo["sample_digest"]}
    assert tv["donors"] == {shared.BPO: bpo["sample_digest"], shared.PATR: patr["sample_digest"]}
    assert sum("reuse" in patr["turns"][f"g0p{i}"][0] for i in range(4)) == 1
    assert [len(w["paths"]) for w in tv["waves"]] == [1, 1, 1, 4]
    assert len(tv["supplements"]) == len(tv["requests"]) == int(supplement)
    assert all("reuse" in t for i in range(4) for t in tv["turns"][f"t{i}"])
    assert all(o["kind"] != "WAIT" for g in (bpo, patr, tv) for p in sampling.segments(g) for o in p["ops"])
    with (public / "audit/manifest.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        assert int(row["provider_receipts"]) == int(row["decisions"]) - int(row["reused"])
    assert bool(int(rows[2]["max_inflight"])) == bool(tv["tokens"]) == supplement
    assert int(rows[2]["sample_paths"]) == 4 + int(supplement)
    assert int(rows[2]["replay_paths"]) == 7
    with (public / "audit/sampling.csv").open() as stream:
        summary = list(csv.DictReader(stream))[-1]
    assert int(summary["sample_fixed"]) == 2 * int(rows[2]["sample_paths"])
    assert int(summary["replay_fixed"]) == 8
    patr["turns"]["g0p0"][0]["reuse"]["index"] += 1
    patr["digest"] = graph_id(patr)
    files[1].write_bytes(canonical(patr) + b"\n")
    with pytest.raises(ValueError, match="BPO decision"):
        approved(public, scope=task)
