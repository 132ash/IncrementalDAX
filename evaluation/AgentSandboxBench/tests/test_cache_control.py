"""Freeze cache decisions from an actual offline replay with a fake VM backend."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.AgentSandboxBench.tests.test_rollout_v2 import Backend, SMOKE
from evaluation.rollout.replay.cache_control import load_control
from evaluation.rollout.events import Recorder, load_campaign, observation
from evaluation.rollout.replay import Replay


def campaign(root, snapshots):
    meta, _ = load_campaign(SMOKE)
    meta.update(strategy="cold-grpo", cache_policy=dict(deterministic=True))
    meta["budgets"]["max_snapshots"] = snapshots
    recorder = Recorder(meta)
    expected = observation(dict(exit_code=0, stdout="", stderr=""))
    for group in ("g0", "g1"):
        after = []
        for branch in ("alice", "bob"):
            def emit(kind, payload, **kw):
                return recorder.emit(kind, branch, payload, group_id=group, **kw)
            emit("ARRIVE", dict(arrival_ns=0), after=after)
            emit("START", {})
            for i, command in enumerate(("shared", branch), 1):
                emit("MODEL_WAIT", dict(observed_wait_ns=0, request_id=branch+str(i), attempts=[],
                                        call_ids=["call"]), turn_id=i)
                emit("TOOL", dict(call_id="call", command=command, expected=expected), turn_id=i)
                emit("TURN_END", dict(call_ids=["call"], history_id=command, continuable=i==1), turn_id=i)
            emit("TERMINAL", dict(terminal_reason="stop"))
            emit("VERIFY", dict(command="true", task_reward=1))
            after = [emit("RETIRE", {})["event_id"]]
    return load_campaign(recorder.seal(root))


def event(receipt, branch, kind, turn, group="g0"):
    return next(r for r in receipt["events"] if
                (r["group_id"], r["branch_id"], r["kind"], r["turn_id"]) == (group, branch, kind, turn))


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.frozen = campaign(self.root / "input", 2)
        self.receipt = await self.replay()

    async def replay(self, control=None):
        backend = Backend()
        result = await Replay(backend, self.frozen, cache=True, control=control).run({})
        self.assertEqual(result["status"], "PASS", result["first_difference"])
        self.assertFalse(backend.live or backend.checkpoints)
        result["service_cleanup"] = dict(verified=True)
        return result

    def read(self, receipt):
        path = self.root / "result.json"
        path.write_text(json.dumps(receipt))
        return load_control(path, *self.frozen)

    async def test_online_control_round_trip(self):
        decisions = self.read(self.receipt)
        self.assertEqual(set(decisions), {e["event_id"] for e in self.frozen[1]
                                          if e["kind"] in ("TOOL", "TURN_END", "VERIFY")})
        for gid in ("g0", "g1"):
            def eid(branch, kind, turn):
                return event(self.receipt, branch, kind, turn, gid)["event_id"]
            source = eid("alice", "TOOL", 1)
            capture = eid("alice", "TURN_END", 1)
            self.assertEqual(decisions[source], dict(cache_hit=False))
            self.assertEqual(decisions[capture], dict(captured=True))
            self.assertEqual(decisions[eid("bob", "TOOL", 1)], dict(cache_hit=True, hit_source=source))
            self.assertEqual(decisions[eid("bob", "TOOL", 2)], dict(cache_hit=False, restore_source=capture))
            self.assertEqual(decisions[eid("bob", "TURN_END", 2)], {})
            self.assertEqual(decisions[eid("bob", "VERIFY", None)], {})
        replayed = await self.replay(decisions)
        self.assertEqual(replayed["cache"], self.receipt["cache"])
        with self.assertRaisesRegex(ValueError, "online"):
            self.read(replayed)

    async def test_redo_without_snapshots(self):
        self.frozen = campaign(self.root / "redo", 0)
        receipt = await self.replay()
        decisions = self.read(receipt)
        source = event(receipt, "alice", "TOOL", 1)["event_id"]
        target = event(receipt, "bob", "TOOL", 2)["event_id"]
        self.assertEqual(decisions[target], dict(cache_hit=False, redo_sources=[source]))
        await self.replay(decisions)

    def test_reject_incomplete_or_unrelated_runs(self):
        for changes in (dict(status="FAIL"), dict(replay_equivalent=False), dict(cache=None),
                        dict(events_sha256="other"), dict(expected_rollouts=1), dict(completed_rollouts=1),
                        dict(service_cleanup={"verified": False}), dict(cache_control_id="prior")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.read(dict(self.receipt, **changes))
        rows = self.receipt["events"]
        for bad in (rows[1:], rows[:-1] + rows[:1], [dict(rows[0], status="BLOCKED"), *rows[1:]],
                    [dict(rows[0], run_id="other"), *rows[1:]]):
            with self.assertRaises(ValueError):
                self.read(dict(self.receipt, events=bad))

    def test_reject_invalid_sources_and_shapes(self):
        foreign = event(self.receipt, "alice", "TOOL", 1, "g1")["event_id"]
        foreign_turn = event(self.receipt, "alice", "TURN_END", 1, "g1")["event_id"]
        turn = event(self.receipt, "bob", "TURN_END", 1)["event_id"]
        hit = event(self.receipt, "bob", "TOOL", 1)["event_id"]
        for i, changes in ((1, dict(hit_source=foreign)), (1, dict(hit_source=hit)),
                           (1, dict(hit_source=turn)), (1, dict(hit_source=[])),
                           (1, dict(cache_hit=1)), (1, dict(cache_bypass=True)),
                           (2, dict(restore_source=turn)), (2, dict(restore_source=foreign_turn)),
                           (2, dict(restore_source=hit)), (2, dict(redo_sources=hit)),
                           (2, dict(redo_sources=[foreign])), (2, dict(redo_sources=[turn]))):
            receipt = copy.deepcopy(self.receipt)
            event(receipt, "bob", "TOOL", i).update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.read(receipt)

    def test_cycles_include_original_causal_edges(self):
        receipt = copy.deepcopy(self.receipt)
        first = event(receipt, "alice", "TOOL", 1)
        later = event(receipt, "bob", "TOOL", 1)
        later.pop("hit_source")
        later.update(cache_hit=False)
        first.update(cache_hit=True, hit_source=later["event_id"])
        with self.assertRaisesRegex(ValueError, "cyclic"):
            self.read(receipt)
        receipt = copy.deepcopy(self.receipt)
        first = event(receipt, "alice", "TOOL", 1)
        first.update(restore_source=event(receipt, "alice", "TURN_END", 1)["event_id"])
        with self.assertRaisesRegex(ValueError, "cyclic"):
            self.read(receipt)
