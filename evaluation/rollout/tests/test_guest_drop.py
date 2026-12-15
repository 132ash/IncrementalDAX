"""Exercise the real replay and capture guards with a simulated AgentENV CLI."""
import asyncio
import json
from types import SimpleNamespace
import uuid

import pytest

from evaluation.rollout.backends import DROP, UPSTREAM, ablation_policy, get_profile
from evaluation.rollout.events import load_campaign
from evaluation.rollout.replay import Replay
from evaluation.rollout.runtime import AgentEnvRuntime
from evaluation.rollout.vm import guest_drop
from evaluation.rollout.tests.test_dag_replay import BranchBackend, oracle, record_group


HOST, GUEST = str(uuid.uuid4()), str(uuid.uuid4())


def samples():
    def point(count, cached):
        return dict(boot_id=GUEST, meminfo_kib={k: cached for k in guest_drop.FIELDS},
                    pgpgin=123, pgpgout=456, drop_pagecache=count)

    return dict(euid=0, procfs=True, written=2, kernel="6.1.175", sync_ns=100, drop_ns=200,
                before_sync=point(5, 10), after_sync=point(5, 11), after_drop=point(6, 12))


class Runtime(AgentEnvRuntime):
    """Use the same branch paths and feedback as the regular offline replay test."""
    def __init__(self, *, backend=DROP, bpo=False):
        target = dict(idax_root="/unused", persistent_shell=True, backend=backend, **ablation_policy(backend))
        super().__init__(SimpleNamespace(url="http://127.0.0.1:1234", profile=get_profile(backend), target=target))
        self.calls = []
        self.bpo = bpo
        self.drift = None
        self.barrier = asyncio.Barrier(3 if bpo else 4)
        self.response = samples()

    async def create(self, workload):
        sid = self._register(dict(stdout=str(uuid.uuid4())), "")
        self.shell.endpoints[sid] = "shell"
        self.shell.locks[sid] = asyncio.Lock()
        return sid

    async def fork(self, snapshot):
        sid = await self.create({})
        self.live[sid] = self.snapshots[snapshot]
        return sid

    async def delete(self, sid):
        del self.live[sid]
        self.shell.retire(sid)

    async def delete_snapshot(self, snapshot):
        del self.snapshots[snapshot]

    exec = BranchBackend.exec

    async def command(self, command, *args):
        sid = args[0] if command == "exec" else args[1]
        self.calls.append((command, self.sandbox_ids[sid]))
        assert sid in self._capturing
        if command == "exec":
            assert args[1:] == ("--", "python3", "-I", "-B", "-S", "-c", guest_drop.PROGRAM, HOST)
            compile(guest_drop.PROGRAM, "<guest>", "exec")
            return dict(exit_code=0, stdout=json.dumps(self.response))
        assert command == "snapshot" and args[0] == "create"
        return dict(stdout="Created snapshot " + self.live[sid])


@pytest.fixture
def owned(monkeypatch):
    calls = []

    def check(session, sid):
        calls.append(sid)
        return dict(host_boot_id=HOST, firecracker_pid=1, service_pid=2)

    monkeypatch.setattr(guest_drop, "_owned", check)
    return calls


def run(replay):
    async def main():
        return await asyncio.wait_for(replay.run({}), 2)

    return asyncio.run(main())


@pytest.mark.parametrize("mode,backend,count", [
    ("grpo", DROP, 0), ("bpo", DROP, 1), ("tv", DROP, 3), ("tv", UPSTREAM, 0),
])
def test_drop_only_on_rollout_snapshot(tmp_path, owned, mode, backend, count):
    runtime = Runtime(backend=backend, bpo=mode == "bpo")
    path = oracle(tmp_path) if mode == "tv" else record_group(tmp_path, bpo=runtime.bpo)
    row = run(Replay(runtime, load_campaign(path), wait="zero"))
    assert row["status"] == "PASS" and not runtime.live and not runtime.snapshots
    assert row["returned_tools"] == row["planned_tools"]
    drops = [event for event in row["events"] if "guest_drop" in event]
    assert len(drops) == len(owned) == count
    assert sum(op == "exec" for op, _ in runtime.calls) == count
    owners = {e["branch_id"]: e["sandbox_id"] for e in row["events"] if e["kind"] in ("START", "FORK")}
    if count == 3:
        assert len({event["sandbox_id"] for event in drops}) == 2
    for event in drops:
        guest_drop.validate_drop(event)
        drop = event["guest_drop"]
        assert drop["cached_reduction_kib"] == -1 and drop["cached_residual_kib"] == 12
        assert drop["sandbox_id"] == owners[event["branch_id"]]
        assert any(runtime.sandbox_ids[sid] == drop["sandbox_id"] for sid in owned)
        assert event["snapshot_id"] in {e["snapshot_id"] for e in row["events"] if e["kind"] == "RELEASE"}
    for i, (operation, owner) in enumerate(runtime.calls):
        if operation == "exec":
            assert runtime.calls[i + 1] == ("snapshot", owner)


@pytest.mark.parametrize("field", ["boot", "host", "vmstat", "meminfo", "write", "timing", "permissions"])
def test_bad_control_aborts_replay_and_retires_vm(tmp_path, owned, field):
    runtime = Runtime(bpo=True)
    reply = runtime.response
    if field == "boot":
        reply["after_sync"]["boot_id"] = str(uuid.uuid4())
    elif field == "host":
        for key in guest_drop.POINTS:
            reply[key]["boot_id"] = HOST
    elif field == "vmstat":
        reply["after_drop"]["drop_pagecache"] += 1
    elif field == "meminfo":
        del reply["before_sync"]["meminfo_kib"]["Dirty"]
    elif field == "write":
        reply["written"] = 1
    elif field == "timing":
        reply["sync_ns"] = 10**15
    elif field == "permissions":
        reply["euid"] = 1000
    replay = Replay(runtime, load_campaign(record_group(tmp_path, bpo=True)), wait="zero")
    with pytest.raises((KeyError, ValueError)):
        run(replay)
    assert runtime.calls == [("exec", "vm-000001")]
    assert not runtime.live and not runtime.snapshots and not runtime._capturing
    assert replay.failure_diagnostics()["interrupted"][0]["guest_drop"]["status"] == "FAIL"


def test_no_unbound_busy_or_repeat_drop(owned):
    runtime = Runtime()
    event = dict(kind="SNAPSHOT", event_id="one", group_id="g", branch_id="a", turn_id=1,
                 payload=dict(purpose="rollout", checkpoint_id="cp"))

    async def capture():
        sid = await runtime.create({})
        runtime.live[sid] = "prefix"
        row = dict(event, run_id="run")
        with pytest.raises(ValueError, match="active rollout"):
            await runtime.snapshot(sid)
        async with runtime.shell.locks[sid]:
            with pytest.raises(RuntimeError, match="foreground"):
                await runtime.rollout_snapshot(sid, event, row)
        for key in guest_drop.POINTS:
            runtime.response[key]["drop_pagecache"] = None
        await runtime.rollout_snapshot(sid, event, row)
        with pytest.raises(ValueError, match="duplicate"):
            await runtime.rollout_snapshot(sid, event, row)

    asyncio.run(capture())
    assert len(owned) == 1
    assert runtime.calls == [("exec", "vm-000001"), ("snapshot", "vm-000001")]
