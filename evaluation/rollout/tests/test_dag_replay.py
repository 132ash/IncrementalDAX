"""Exercise replay concurrency and inheritance without a model or VM backend."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest

from evaluation.rollout.events import Recorder, feedback, identity, load_campaign, observation
from evaluation.rollout.offline_prefix import compile_campaign
from evaluation.rollout.replay import Replay, physical_events, timing_plan
from evaluation.rollout.replay.parent import audit_replacements


SMOKE = Path(__file__).resolve().parents[2] / "workloads/campaigns/offline-smoke/campaign.json"
PATHS = ("ABCDE", "ABFGH", "ABCDI", "ABFJK")


def result(state, code=0):
    return dict(stdout="", stderr="", exit_code=code, shell_state_id=identity(state))


def record_group(directory, bpo=False):
    meta, _ = load_campaign(SMOKE)
    meta.update(strategy="bpo" if bpo else "cold-grpo", group_size=4,
                source="live_llm", build_id="test-only")
    if bpo:
        meta["branch_turn"] = 2
    else:
        meta["guide"] = dict(mode="history", selection="subtrees-v1", guidance="test-only")
    meta["budgets"].update(max_live_vms=4, max_snapshots=int(bpo), wall_seconds=None)
    trace = Recorder(meta)
    cut = dict(checkpoint_id="s", history_id="AB")
    for i, path in enumerate(PATHS):
        trace.now = lambda i=i: i * 10**12 + len(trace.events)
        name = path[-1]
        if bpo and i:
            trace.emit("FORK", name, dict(cut, parent_branch_id="E", parent_turn_id=2), after=[select])
        else:
            # Serial collection times must never become delays for this one arrival.
            arrival = dict(arrival_ns=0)
            if not bpo:
                source, depth = [(None, 0), ("E", 2), ("E", 4), ("H", 3)][i]
                arrival["reference"] = dict(source_branch_id=source, turns=depth,
                                            prefix_sha256=identity([[c] for c in path[:depth]]))
            trace.emit("ARRIVE", name, arrival)
            trace.emit("START", name, {})
        start = 3 if bpo and i else 1
        for t in range(start, len(path) + 2):
            command = path[t-1:t]
            calls = [command] if command else []
            trace.emit("MODEL_WAIT", name, dict(request_id=name+str(t), attempts=[],
                       observed_wait_ns=10*t+i, call_ids=calls), turn_id=t)
            if calls:
                out = result(path[:t])
                trace.emit("TOOL", name, dict(command=command, call_id=command,
                           expected=observation(out), feedback_id=identity(feedback(out))), turn_id=t)
            trace.emit("TURN_END", name, dict(continuable=bool(command), call_ids=calls,
                       history_id=path[:t]), turn_id=t)
            if bpo and not i and t == 2:
                trace.emit("SNAPSHOT", name, dict(cut, purpose="rollout", trigger="decision_boundary"), turn_id=t)
        trace.emit("TERMINAL", name, dict(terminal_reason="stop"))
        trace.emit("VERIFY", name, dict(command=path, task_reward=int(i != 2),
                   verifier=dict(exit_code=int(i == 2))))
        trace.emit("RETIRE", name, {})
        if bpo and not i:
            select = trace.emit("SELECT", name, dict(rule="decision_boundary", checkpoints=["s"]))["event_id"]
    if bpo:
        trace.emit("RELEASE", "E", dict(checkpoint_id="s"))
    return trace.seal(directory)


class BranchBackend:
    def __init__(self, *, bpo=False, drift=None):
        self.live = {}
        self.cuts = set()
        self.trunk = None
        self.barrier = asyncio.Barrier(3 if bpo else 4)
        self.bpo = bpo
        self.drift = drift

    async def create(self, workload):
        sid = object()
        self.live[sid] = ""
        if self.bpo:
            self.trunk = sid
        return sid

    async def delete(self, sid):
        del self.live[sid]

    async def exec(self, sid, step):
        cmd = step["command"]
        if cmd in PATHS:
            assert self.live[sid] == cmd
            if not self.drift and (not self.bpo or cmd != PATHS[0]):
                await self.barrier.wait()
            failure = 2 if self.drift == "exit" else 1
            return result(cmd, failure if cmd == PATHS[2] else 0)
        self.live[sid] += cmd
        return result("drift" if self.drift == cmd else self.live[sid])

    async def snapshot(self, sid):
        state = self.live[sid]
        self.cuts.add(state)
        return state

    async def fork(self, snapshot):
        assert snapshot in self.cuts
        if self.bpo:
            assert self.trunk not in self.live
        sid = object()
        self.live[sid] = snapshot
        return sid

    async def delete_snapshot(self, snapshot):
        assert all(not path.startswith(snapshot) for path in self.live.values())
        self.cuts.remove(snapshot)


def replay(path, **opts):
    campaign = load_campaign(path)
    backend = BranchBackend(**opts)

    async def run():
        return await asyncio.wait_for(Replay(backend, campaign).run({}), 2)

    row = asyncio.run(run())
    assert not backend.live and not backend.cuts
    rows = {e["event_id"]: e for e in row["events"]}
    for event in campaign[1]:
        actual = rows[event["event_id"]]
        assert all(rows[dep]["end_ns"] <= actual["start_ns"] for dep in event["after"])
        if actual["kind"] == "MODEL_WAIT" and actual["status"] == "PASS":
            assert actual["requested_ns"] == event["payload"]["observed_wait_ns"]
    return row


def oracle(directory):
    return compile_campaign(record_group(directory / "cold"), None, directory / "tv", from_guide=True)


def test_serial_arrivals_replay_concurrently_with_nested_state_and_individual_waits(tmp_path):
    derived = oracle(tmp_path)
    source = tmp_path / "cold/campaign.json"
    cold, tv = replay(source), replay(derived)
    assert timing_plan(load_campaign(source)[1])["critical_path_ns"] == sum(10*t + 3 for t in range(1, 7))
    assert cold["status"] == tv["status"] == "PASS"
    assert cold["timing"]["wait_requested_ns"] == tv["timing"]["wait_requested_ns"]
    assert (cold["returned_tools"], tv["returned_tools"]) == (20, 11)
    assert {s["checkpoint_id"] for s in tv["snapshot_lifetimes"]} == {
        e["payload"]["checkpoint_id"] for e in load_campaign(derived)[1] if e["kind"] == "SNAPSHOT"}
    assert len(tv["snapshot_lifetimes"]) == 3
    assert (tv["successful_rollouts"], tv["verified_rollouts"]) == (3, 4)


@pytest.mark.parametrize("policy,restores", [("resume", 3), ("restore", 6)])
def test_parent_policy_preserves_nested_paths_and_parallel_restores(tmp_path, policy, restores):
    class Concurrent(BranchBackend):
        def __init__(self):
            super().__init__()
            self.owners, self.gates = {}, {}

        async def snapshot(self, sid):
            snap = await super().snapshot(sid)
            self.owners[snap] = sid
            self.gates[snap] = asyncio.Barrier(2)
            return snap

        async def fork(self, snapshot):
            if policy == "restore":
                assert self.owners[snapshot] not in self.live
                # A serial owner-first implementation cannot pass this gate.
                await self.gates[snapshot].wait()
            return await super().fork(snapshot)

    campaign = load_campaign(oracle(tmp_path))
    frozen = deepcopy(campaign)
    backend = Concurrent()
    engine = Replay(backend, campaign, wait="zero", parent_policy=policy)

    async def run():
        return await asyncio.wait_for(engine.run({}), 2)

    result = asyncio.run(run())
    assert not backend.live and not backend.cuts
    assert result["status"] == "PASS" and result["parent_policy"] == policy
    assert campaign == frozen and len(result["events"]) == len(frozen[1])
    assert result["physical_restores"] == restores
    assert result["returned_tools"] == 11
    assert result["completed_rollouts"] == result["verified_rollouts"] == len(result["logical_lifetimes"]) == 4
    assert len(result["vm_lifetimes"]) == 1 + restores
    audit_replacements(result, campaign[0]["strategy"])
    expanded = physical_events(result["events"])
    assert sum(e["kind"] == "START" for e in expanded) == 1
    assert sum(e["kind"] == "SNAPSHOT" for e in expanded) == 3
    assert sum(e["kind"] == "FORK" for e in expanded) == restores
    assert sum(e["kind"] == "RETIRE" for e in expanded) == 1 + restores
    assert len({e["sandbox_id"] for e in result["vm_lifetimes"]}) == 1 + restores
    if policy == "restore":
        cut = next(e for e in expanded if e["kind"] == "SNAPSHOT")
        new = cut["parent_restore"]
        new["sandbox_id"] = cut["sandbox_id"]
        with pytest.raises(ValueError, match="wrong parent VM"):
            audit_replacements(result, campaign[0]["strategy"])


def test_parent_reconnect_failure_is_reported_and_cleaned_up(tmp_path):
    class Broken(BranchBackend):
        async def fork(self, snapshot):
            if snapshot == "AB":
                raise RuntimeError("lost saved shell")
            return await super().fork(snapshot)

    backend = Broken()
    engine = Replay(backend, load_campaign(oracle(tmp_path)), wait="zero", parent_policy="restore")
    row = asyncio.run(engine.run({}))
    assert row["status"] == "FAIL" and row["infra_status"] == "error"
    cut = next(e for e in row["events"] if e["kind"] == "SNAPSHOT")
    assert cut["parent_restore"]["reason"] == "lost saved shell"
    assert not backend.live and not backend.cuts


def test_bpo_waits_for_trunk_and_restores_three_siblings_together(tmp_path):
    row = replay(record_group(tmp_path, bpo=True), bpo=True)
    assert row["status"] == "PASS"
    assert (row["returned_tools"], len(row["snapshot_lifetimes"])) == (14, 1)


def test_shared_state_drift_blocks_only_that_subtree(tmp_path):
    row = replay(oracle(tmp_path), drift="D")
    bad = row["first_difference"]
    assert row["status"] == "FAIL" and bad["execution_match"]
    assert bad["different"] == ["shell_state_id"]
    assert {t["branch_id"] for t in row["terminal"]} == {"H", "K"}


def test_different_verifier_exit_cannot_hide_behind_same_zero_reward(tmp_path):
    row = replay(record_group(tmp_path), drift="exit")
    assert row["status"] == "FAIL"
    assert row["first_difference"]["reason"] == "verifier exit differs"
    assert row["first_difference"]["task_reward"] == 0


def test_zero_model_delay_with_separate_post_snapshot_pause(tmp_path):
    from evaluation.AgentSandboxBench.tests.test_rollout_v2 import Clock

    campaign = load_campaign(oracle(tmp_path))
    clock = Clock()
    backend = BranchBackend()
    engine = Replay(backend, campaign, wait="zero", clock=clock, checkpoint_pause_ns=100_000_000)
    row = asyncio.run(engine.run({}))
    assert row["status"] == "PASS" and not backend.live and not backend.cuts
    assert row["timing"]["wait_requested_ns"] == row["timing"]["wait_actual_ns"] == 0
    assert row["timing"]["checkpoint_pause_ns"] == row["elapsed_ns"] == 300_000_000
    assert row["timing"]["lifecycle_ns"] == 0
    assert all(e["requested_ns"] == e["actual_ns"] == 0 for e in row["events"] if e["kind"] == "MODEL_WAIT")
    assert [d for d in clock.delays if d] == [100_000_000] * 3
    assert timing_plan(campaign[1])["wait_ns"] > 0
