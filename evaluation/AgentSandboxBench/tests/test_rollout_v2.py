import asyncio
import copy
import json
from itertools import product
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parents[1] / "scripts")]
from evaluation.rollout.backends import A_DEFAULTS, IDAX, MAIN_BACKENDS, UPSTREAM, require_upstream
from evaluation.rollout.replay.cache_control import load_control
from evaluation.rollout.events import Recorder, TraceState, load_campaign, observation, wait_components
from evaluation.rollout.matrix import (campaign_cases, campaign_workload, target_identity,
                                       validate_receipt, validate_sampling_target)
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

    async def test_fixed_model_actions_survive_parent_output_changes(self):
        meta = dict(self.meta, source="live_llm", build_id="upstream")
        first = next(e for e in self.events if e["kind"] == "TOOL")
        first["payload"]["expected"]["exit_code"] = 1
        for exit_code in (1, 0):
            backend = Backend()
            execute = backend.exec

            async def changed(sid, step):
                res = await execute(sid, step)
                if step["command"] == first["payload"]["command"]:
                    res.update(stdout="changed pid and time", exit_code=exit_code)
                return res

            backend.exec = changed
            result = await Replay(backend, (meta, self.events), clock=Clock()).run({})
            self.assertEqual(result["status"], "PASS" if exit_code == 1 else "FAIL")
            self.assertFalse(result["strict_equivalent"])
            self.assertEqual(result["different_tool_ids"], [first["event_id"]])
            self.assertEqual((result["returned_tools"], result["planned_tools"]), (3, 3))
            self.assertEqual((result["verified_rollouts"], result["successful_rollouts"]), (2, 2))
            self.assertEqual(result["timing"]["wait_requested_ns"], 17 * NS)
            self.assertFalse(backend.live or backend.checkpoints)

    async def test_missing_verifier_does_not_count_as_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            campaign = load_campaign(record_cold(tmp))
            result = await Replay(Backend(), campaign, verify=True).run({})
            self.assertEqual(result["status"], "FAIL")
            self.assertEqual(result["completed_rollouts"], 2)
            self.assertEqual(len(result["unverified_branches"]), 2)
            self.assertEqual(result["verified_rollouts"], 0)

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

    async def test_failed_retire_stops_waiting_allocations_without_wall_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta, events = load_campaign(record_cold(tmp))
        meta["budgets"].update(max_live_vms=1, wall_seconds=None)

        class FailingMonitor:
            async def milestone(self, label, **kwargs):
                if label == "before_final_retire":
                    raise RuntimeError("monitor failed")

        for fault in ("monitor", "delete"):
            with self.subTest(fault=fault):
                backend = Backend()
                deleted = []
                original = backend.delete

                async def delete(sid):
                    deleted.append(sid)
                    if fault == "delete" and len(deleted) == 1:
                        raise RuntimeError("delete failed")
                    await original(sid)

                backend.delete = delete
                monitor = FailingMonitor() if fault == "monitor" else None
                replay = Replay(backend, (meta, events), wait="zero", monitor=monitor)
                with self.assertRaisesRegex(RuntimeError, fault + " failed"):
                    await asyncio.wait_for(replay.run({}), 2)
                self.assertEqual(backend.counter, 1)
                self.assertFalse(backend.live)
                self.assertEqual(deleted, [1, 1] if fault == "delete" else [1])
                self.assertIn(("RETIRE", "ERROR"), [(r["kind"], r["status"])
                                                     for r in replay.failure_diagnostics()["interrupted"]])

    async def test_roundtrip_and_online_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = record_cold(tmp)
            campaign = load_campaign(path)
            self.assertEqual(campaign[1][3]["payload"]["command"], "  cd /tmp\n")
            backend = Backend()
            result = await Replay(backend, campaign, cache=True, verify=False).run({})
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
            replay = await Replay(Backend(), campaign, cache=True, control=decisions, verify=False).run({})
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
        with self.assertRaises(ValueError):
            require_upstream(IDAX)
        cases = campaign_cases(self.meta, MAIN_BACKENDS, 6)
        self.assertEqual([r["backend"] for r in cases], [UPSTREAM, IDAX, IDAX, UPSTREAM] * 3)
        self.assertEqual(len({r["case_id"] for r in cases}), 12)
        cases2 = campaign_cases(self.meta, MAIN_BACKENDS, 6, host=dict(kernel="alternate"))
        self.assertNotEqual(cases[0]["case_id"], cases2[0]["case_id"])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(main(["--campaign", str(SMOKE), "--output", tmp]), 0)
            plan = json.loads((Path(tmp)/"plan.json").read_text())
            self.assertEqual({r["backend"] for r in plan["cases"]}, set(MAIN_BACKENDS))
            for row in plan["cases"]:
                self.assertEqual(row["think_time"], "recorded")
                self.assertEqual({k: row[k] for k in A_DEFAULTS}, A_DEFAULTS)

    def test_four_switch_combinations_separate_cases_but_keep_c_configuration(self):
        configs = {name: set() for name in MAIN_BACKENDS}
        case_ids = set()
        with tempfile.TemporaryDirectory() as tmp:
            for direct, damon in product(("off", "on"), repeat=2):
                flags = dict(a_direct_io=direct == "on", a_damon=damon == "on")
                self.assertEqual(main(["--campaign", str(SMOKE), "--output", tmp,
                                       "--a-direct-io", direct, "--a-damon", damon]), 0)
                cases = json.loads((Path(tmp)/"plan.json").read_text())["cases"]
                self.assertEqual([r["backend"] for r in cases], list(MAIN_BACKENDS))
                for row in cases:
                    self.assertEqual({k: row[k] for k in flags}, flags)
                    configs[row["backend"]].add(row["config_id"])
                    case_ids.add(row["case_id"])
                    for key in flags:
                        wrong = dict(row, **{key: not flags[key]})
                        with self.assertRaisesRegex(ValueError, key):
                            validate_receipt(row, wrong)
        self.assertEqual(len(case_ids), 8)
        self.assertEqual(len(configs[UPSTREAM]), 4)
        self.assertEqual(len(configs[IDAX]), 1)

    def test_reference_is_bound_to_captured_a_settings(self):
        flags = dict(a_direct_io=True, a_damon=False)
        target = dict(build_id="pinned", tools_version="tools", **flags)
        meta = dict(self.meta, build_id="pinned", sampling_a_settings=flags,
                    sampling_config_id=target_identity(UPSTREAM, target, self.meta))
        validate_sampling_target(meta, target, reference=True)
        with self.assertRaisesRegex(ValueError, "cache policy"):
            validate_sampling_target(dict(meta, sampling_cold=False),
                                     dict(target, drop_host_caches=True), reference=True)
        from evaluation.rollout.events import TraceState
        for malformed in (None, {}, {"a_direct_io": 1, "a_damon": False}, dict(flags, unused=False)):
            with self.assertRaises(ValueError):
                TraceState(dict(meta, sampling_a_settings=malformed))
        for key in flags:
            changed = dict(target, **{key: not flags[key]})
            validate_sampling_target(meta, changed, reference=False)
            with self.assertRaisesRegex(ValueError, "switches"):
                validate_sampling_target(meta, changed, reference=True)
        for key in ("build_id", "tools_version"):
            validate_sampling_target(meta, dict(target, **{key: "other"}), reference=False)
            with self.assertRaises(ValueError):
                validate_sampling_target(meta, dict(target, **{key: "other"}), reference=True)

    def test_milestones_by_branch(self):
        policy = MonitorPolicy(calibrate=lambda label: {})
        for branch in ("a", "a", "b"):
            policy.milestone("after_fork_ready", group_id="g", branch_id=branch, generation=1)
        self.assertEqual(len(policy.records), 2)
