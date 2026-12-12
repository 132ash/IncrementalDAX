import asyncio
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parents[1] / "scripts")]
from evaluation.rollout.backends import MAIN_BACKENDS, require_upstream
from evaluation.rollout.cache_control import load_control
from evaluation.rollout.events import Recorder, TraceState, load_campaign, observation, wait_components
from evaluation.rollout.matrix import campaign_cases, campaign_workload
from evaluation.rollout.replay import Replay, timing_plan, wait_ns
from monitor_profiles import MonitorPolicy
from run_evaluation_matrix import main

SMOKE = ROOT / "evaluation/workloads/campaigns/offline-smoke/campaign.json"
NS = 10**9


class Clock:
    def __init__(self):
        self.t = 0
        self.delays = []

    def now(self):
        return self.t

    async def until(self, deadline):
        self.delays.append(deadline - self.t)
        self.t = max(deadline, self.t)


class Backend:
    def __init__(self):
        self.live = set()
        self.calls = []
        self.checkpoints = set()
        self.counter = 0
        self.differ = False

    async def create(self, workload):
        self.counter += 1
        self.live.add(self.counter)
        return self.counter

    async def exec(self, sid, step):
        assert sid in self.live and step["persistent"]
        cmd = step["command"]
        self.calls.append(cmd)
        stdout = ""
        if cmd.startswith("exec 8"):
            stdout = "parent alpha\n"
        if cmd.startswith("read -r next"):
            stdout = "oops" if self.differ else "parent beta\n"
        return dict(stdout=stdout, stderr="", exit_code=0, tool_wall_ns=5)

    async def snapshot(self, sid):
        assert sid in self.live
        handle = (sid, len(self.calls))
        self.checkpoints.add(handle)
        return handle

    async def fork(self, snapshot):
        assert snapshot in self.checkpoints
        return await self.create(None)

    async def delete(self, sid):
        self.live.remove(sid)

    async def delete_snapshot(self, snapshot):
        self.checkpoints.remove(snapshot)


def record_cold(directory):
    meta, _ = load_campaign(SMOKE)
    meta.update(strategy="cold-grpo", cache_policy=dict(deterministic=True), group_size=2)
    meta["budgets"]["max_snapshots"] = 2
    r = Recorder(meta)
    for branch in ("alice", "bob"):
        r.emit("ARRIVE", branch, dict(arrival_ns=0))
        r.emit("START", branch, {})
        for t, command in enumerate(("  cd /tmp\n", branch, None), 1):
            calls = [str(t)] if command else []
            r.emit("MODEL_WAIT", branch, dict(request_id=branch+str(t), attempts=[],
                                               observed_wait_ns=0, call_ids=calls), turn_id=t)
            if command:
                r.emit("TOOL", branch, dict(call_id=str(t), command=command,
                                            expected=observation(dict(stdout="", stderr="", exit_code=0))), turn_id=t)
            r.emit("TURN_END", branch, dict(call_ids=calls, continuable=bool(calls),
                                           history_id=branch+str(t)), turn_id=t)
        r.emit("TERMINAL", branch, dict(terminal_reason="stop"))
        r.emit("RETIRE", branch, {})
    return r.seal(directory)


class V2Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.meta, self.events = load_campaign(SMOKE)

    async def test_two_siblings_and_frozen_waits(self):
        clock, backend = Clock(), Backend()
        result = await Replay(backend, (self.meta, self.events), clock=clock).run(campaign_workload(self.meta))
        self.assertEqual(result["status"], "PASS", result["first_difference"])
        self.assertEqual((result["completed_rollouts"], result["successful_rollouts"]), (2, 2))
        self.assertEqual([e["kind"] for e in result["events"][2:6]], ["MODEL_WAIT", "TOOL", "TOOL", "TURN_END"])
        self.assertEqual(len(result["tools"]), 3)
        self.assertEqual(timing_plan(self.events), dict(wait_ns=17*NS, critical_path_ns=12*NS))
        self.assertEqual(sorted(clock.delays), [0, 2*NS, 3*NS, 5*NS, 7*NS])
        self.assertEqual(result["timing"]["wait_actual_ns"], 17*NS)
        self.assertFalse(backend.live or backend.checkpoints)

    async def test_stop_only_divergent_path(self):
        backend = Backend()
        backend.differ = True
        result = await Replay(backend, (self.meta, self.events), wait="zero").run({})
        self.assertEqual(result["first_difference"]["kind"], "TOOL")
        self.assertEqual(result["infra_status"], "ok")
        self.assertEqual([result["completed_rollouts"], result["expected_rollouts"]], [1, 2])
        self.assertFalse(backend.live or backend.checkpoints)

    async def test_cancel_during_tool_releases(self):
        backend, started = Backend(), asyncio.Event()
        original = backend.exec

        async def block(sid, step):
            if step["command"].startswith("read -r next"):
                started.set()
                await asyncio.Event().wait()
            return await original(sid, step)
        backend.exec = block
        task = asyncio.create_task(Replay(backend, (self.meta, self.events), wait="zero").run({}))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(backend.live or backend.checkpoints)

    async def test_roundtrip_and_online_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = record_cold(tmp)
            campaign = load_campaign(path)
            self.assertEqual(campaign[1][3]["payload"]["command"], "  cd /tmp\n")
            backend = Backend()
            result = await Replay(backend, campaign, cache=True).run({})
            self.assertEqual(result["status"], "PASS", result["first_difference"])
            self.assertEqual(result["completed_rollouts"], 2)
            self.assertEqual(result["cache"]["hits"], 1)
            self.assertEqual(result["cache"]["restores"], 1)
            self.assertFalse(backend.live or backend.checkpoints)
            self.assertEqual(len(result["logical_lifetimes"]), 2)
            self.assertEqual(len(result["snapshot_lifetimes"]), result["cache"]["captures"])
            receipt = Path(tmp) / "result.json"
            receipt.write_text(json.dumps(dict(result, service_cleanup=dict(verified=True))))
            decisions = load_control(receipt, *campaign)
            replay = await Replay(Backend(), campaign, cache=True, control=decisions).run({})
            self.assertEqual(replay["status"], "PASS", replay["first_difference"])
            self.assertEqual(replay["cache"]["restores"], 1)
            self.assertTrue(replay["cache_control_id"])
            events = path.parent / "events.jsonl"
            events.write_bytes(events.read_bytes().replace(b"cd /tmp", b"cd /other"))
            with self.assertRaisesRegex(ValueError, "changed"):
                load_campaign(path)

    def test_illegal_boundaries_and_dependencies(self):
        def reject(index, change):
            events = copy.deepcopy(self.events)
            change(events[index])
            state = TraceState(self.meta)
            with self.assertRaises(ValueError):
                for e in events:
                    state.consume(e)
                state.finish()
        reject(4, lambda e: e["payload"].update(call_id="A"))
        reject(2, lambda e: e["payload"].pop("observed_wait_ns"))
        reject(3, lambda e: e.update(turn_id=2))
        reject(5, lambda e: e["payload"].update(continuable=False))
        reject(6, lambda e: e["payload"].update(purpose="diagnostic"))
        reject(8, lambda e: e["payload"].update(parent_turn_id=0))
        reject(8, lambda e: e["payload"].update(history_id="wrong"))
        reject(8, lambda e: e.update(after=["e8"]))
        reject(23, lambda e: e.update(after=["e7", "e6"]))
        reject(0, lambda e: e["payload"].update(api_key="private"))
        reject(1, lambda e: e.update(event_id="e0"))

    def test_wait_components(self):
        p = dict(observed_wait_ns=100, attempts=[dict(start_ns=15, end_ns=45), dict(start_ns=70, end_ns=100)],
                 queue_ns=10, backoff_ns=20, ready_ns=0, decision_ns=100)
        self.assertEqual(wait_components(p)["processing_ns"], 10)
        self.assertEqual([wait_ns(p, m) for m in ("recorded", "zero", "fixed:4", "scaled:0.5", "request-only")],
                         [100, 0, 4*NS, 50, 60])
        with self.assertRaises(ValueError):
            wait_components(dict(p, backoff_ns=60))
        with self.assertRaises(ValueError):
            wait_ns(p, "scaled:-1")

    def test_mode_switch_and_balance(self):
        for backend in MAIN_BACKENDS[1:]:
            with self.assertRaises(ValueError):
                require_upstream(backend)
        cases = campaign_cases(self.meta, MAIN_BACKENDS, 6)
        self.assertEqual(len({tuple(r["backend"] for r in cases[i:i+3]) for i in range(0,18,3)}), 6)
        self.assertEqual(len(set(r["case_id"] for r in cases)), 18)
        cases2 = campaign_cases(self.meta, MAIN_BACKENDS, 6, host=dict(kernel="alternate"))
        self.assertNotEqual(cases[0]["case_id"], cases2[0]["case_id"])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(main(["--campaign", str(SMOKE), "--output", tmp]), 0)
            plan = json.loads((Path(tmp)/"plan.json").read_text())
            self.assertEqual({r["backend"] for r in plan["cases"]}, set(MAIN_BACKENDS))
            self.assertTrue(all(r["think_time"] == "recorded" for r in plan["cases"]))

    def test_milestones_by_branch(self):
        policy = MonitorPolicy(calibrate=lambda label: {})
        for branch in ("a", "a", "b"):
            policy.milestone("after_fork_ready", group_id="g", branch_id=branch, generation=1)
        self.assertEqual(len(policy.records), 2)
