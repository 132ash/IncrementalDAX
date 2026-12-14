"""Compile and replay a synthetic four-path cold group without starting guests."""
import asyncio
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from evaluation.AgentSandboxBench.tests.test_rollout_v2 import Backend, Clock, SMOKE, main as matrix
from evaluation.rollout.capture_report import compare_event
from evaluation.rollout.events import Recorder, TraceState, feedback, identity, load_campaign, observation
from evaluation.rollout.offline_prefix import compile_campaign, main
from evaluation.rollout.replay import Replay, timing_plan


POLICY = dict(deterministic=True, allowed_commands=["pwd", "ls", "left", "right"])
HISTORY = {
    "a": [["pwd", "ls"], ["cat README"], ["cat NOTES"], ["echo a"], []],
    "b": [["pwd", "ls"], ["cat LICENSE"], ["echo b"], []],
    "c": [["pwd", "ls"], ["cat README"], ["cat NOTES"], ["echo c"], []],
    "d": [["pwd", "ls"], ["cat LICENSE"], ["echo d"], []],
}
REFERENCES = {"a": (None, 0), "b": ("a", 1), "c": ("a", 3), "d": ("b", 2)}


def cold(directory, *, split=False, mismatch=False, source="live_llm", guide=None, references=None,
         change_state=None, bad_digest=False):
    meta, _ = load_campaign(SMOKE)
    meta.update(campaign_id="cold", strategy="cold-grpo", source=source, build_id="test-only", group_size=4)
    if guide:
        meta["guide"] = guide
    if references:
        meta["guide"] = dict(mode="history", guidance="test")
    meta["budgets"].update(max_live_vms=4, max_snapshots=0)
    r = Recorder(meta)
    for i, name in enumerate("abcd"):
        second = ("left" if i < 2 else "right") if split else "left"
        path = (["pwd", "ls"], [second], [name], [])
        arrival = dict(arrival_ns=i)
        if references:
            path = HISTORY[name]
            parent, count = references[name]
            digest = identity(HISTORY[parent][:count] if parent else [])
            arrival = dict(arrival_ns=0, reference=dict(
                source_branch_id=parent, turns=count, prefix_sha256=identity([]) if bad_digest else digest))
        r.emit("ARRIVE", name, arrival)
        r.emit("START", name, {})
        for turn, commands in enumerate(path, 1):
            calls = [f"{name}-{turn}-{j}" for j in range(len(commands))]
            r.emit("MODEL_WAIT", name, dict(request_id=name + str(turn), call_ids=calls,
                   attempts=[dict(start_ns=0, end_ns=1)], observed_wait_ns=10 * turn + 6 - 2*i), turn_id=turn)
            for cmd, cid in zip(commands, calls):
                changed = mismatch and name == "d" and cmd == "ls"
                result = dict(stdout="different" if changed else "", stderr="", exit_code=0)
                if references:
                    result["shell_state_id"] = identity("changed" if (name, cmd) == change_state else "test")
                r.emit("TOOL", name, dict(command=cmd, call_id=cid, expected=observation(result),
                       feedback_id=identity(feedback(result))), turn_id=turn)
            r.emit("TURN_END", name, dict(call_ids=calls, history_id=name + str(turn),
                   continuable=bool(commands)), turn_id=turn)
        r.emit("TERMINAL", name, dict(terminal_reason="stop"))
        r.emit("VERIFY", name, dict(command="grade-" + name, task_reward=int(name != "c")))
        r.emit("RETIRE", name, {})
    return r.seal(directory)


class GradedBackend(Backend):
    async def exec(self, sid, step):
        result = await super().exec(sid, step)
        result["shell_state_id"] = identity("test")
        if step["command"] == "grade-c":
            result["exit_code"] = 1
        return result


class PrefixTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def compile(self, policy=POLICY, **options):
        src = cold(self.root / "cold", **options)
        return load_campaign(compile_campaign(src, policy, self.root / "oracle"))

    def test_cli_preserves_decisions_rewards_and_matrix_inputs(self):
        src = cold(self.root / "cold")
        policy = self.root / "policy.json"
        policy.write_text(json.dumps(POLICY))
        out = self.root / "oracle"
        self.assertEqual(main(["--campaign", str(src), "--allowlist", str(policy), "--output", str(out)]), 0)
        meta, original = load_campaign(src)
        path = out / "campaign.json"
        derived, events = load_campaign(path)
        info = derived["offline_prefix"]
        self.assertEqual(info["source_events_sha256"], meta["events_sha256"])
        self.assertEqual(derived["budgets"]["max_snapshots"], 1)
        self.assertEqual(meta["budgets"]["max_snapshots"], 0)
        self.assertEqual((info["original_tools"], info["executed_tools"], info["shared_tools"]), (16, 7, 9))
        self.assertEqual((info["virtual_waits"], info["forks"], info["snapshots"]), (6, 3, 1))
        self.assertEqual([e["turn_id"] for e in events if e["kind"] == "SNAPSHOT"], [2])
        self.assertEqual([e["payload"]["command"] for e in events if e["payload"].get("oracle_shared")],
                         ["pwd", "ls", "left"])
        old = {e["event_id"]: e for e in original if e["kind"] == "MODEL_WAIT"}
        for e in events:
            if e["kind"] == "MODEL_WAIT":
                original_event = old.pop(e["payload"]["source_event_id"])
                self.assertEqual(e["branch_id"], original_event["branch_id"])
                self.assertEqual(e["turn_id"], original_event["turn_id"])
                self.assertLessEqual(original_event["payload"].items(), e["payload"].items())
        self.assertFalse(old)
        plan = self.root / "plan"
        self.assertEqual(matrix(["--campaign", str(path), "--output", str(plan), "--rounds", "1"]), 0)
        matrix_plan = json.loads((plan / "plan.json").read_text())
        self.assertEqual(matrix_plan["timing"]["wait_ns"], timing_plan(original)["wait_ns"])
        self.assertEqual([c["expected_rollouts"] for c in matrix_plan["cases"]], [4, 4])
        self.replay(derived, events)

    def replay(self, meta, events):
        backend = GradedBackend()
        result = asyncio.run(Replay(backend, (meta, events), clock=Clock()).run({}))
        self.assertEqual(result["status"], "PASS", result["first_difference"])
        self.assertEqual((result["verified_rollouts"], result["successful_rollouts"]), (4, 3))
        terminal = {t["branch_id"]: t for t in result["terminal"]}
        for event, row in zip(events, result["events"]):
            self.assertEqual(compare_event(event, row, terminal[event["branch_id"]], "recorded")["status"], "PASS")
        self.assertFalse(backend.live or backend.checkpoints)

    def test_changed_feedback_cannot_feed_a_shared_snapshot(self):
        class Changed(GradedBackend):
            async def exec(self, sid, step):
                result = await super().exec(sid, step)
                if step["command"] == "pwd":
                    result["stdout"] = "/wrong/source"
                return result
        backend = Changed()
        result = asyncio.run(Replay(backend, self.compile(), clock=Clock()).run({}))
        self.assertFalse(result["replay_equivalent"])
        self.assertIn("shared prefix feedback differs", result["first_difference"]["reason"])
        self.assertFalse(backend.live or backend.checkpoints)

    def test_nested_splits_follow_whole_turns(self):
        meta, events = self.compile(split=True)
        info = meta["offline_prefix"]
        self.assertEqual((info["snapshots"], info["forks"], info["shared_tools"]), (3, 3, 8))
        self.assertEqual([e["turn_id"] for e in events if e["kind"] == "SNAPSHOT"], [1, 2, 2])
        self.replay(meta, events)

    def test_history_references_form_two_distinct_subtrees(self):
        src = cold(self.root / "source", references=REFERENCES)
        _, original = load_campaign(src)
        path = compile_campaign(src, None, self.root / "oracle", from_guide=True)
        meta, events = load_campaign(path)
        self.assertEqual(load_campaign(src)[1], original)
        info = meta["offline_prefix"]
        self.assertEqual(info["allowlist_source"], "history")
        self.assertEqual(info["roots"], [["a", "b", "c", "d"]])
        self.assertEqual([(s["turn"], s["owner"], s["groups"]) for s in info["splits"]],
                         [(1, "a", [["a", "c"], ["b", "d"]]),
                          (3, "a", [["a"], ["c"]]), (2, "b", [["b"], ["d"]])])
        self.assertEqual((info["snapshots"], info["forks"], info["shared_tools"]), (3, 3, 9))
        self.assertEqual({n: (v["source_branch_id"], v["matched_turns"]) for n, v in info["matches"].items()},
                         REFERENCES)
        self.assertEqual({n: v["shared_turns"] for n, v in info["matches"].items()},
                         dict(a=3, b=2, c=3, d=2))
        self.assertEqual(timing_plan(original)["wait_ns"], timing_plan(events)["wait_ns"])
        self.assertTrue(all(e["payload"]["arrival_ns"] == 0 and not e["after"]
                            for e in events if e["kind"] == "ARRIVE"))
        self.replay(meta, events)

    def test_history_uses_actual_depth_even_if_model_deviates_or_continues_matching(self):
        refs = dict(REFERENCES, c=("a", 2), d=("a", 3))
        src = cold(self.root / "source", references=refs)
        meta, _ = load_campaign(compile_campaign(src, None, self.root / "oracle", from_guide=True))
        matches = meta["offline_prefix"]["matches"]
        self.assertEqual(matches["c"], dict(source_branch_id="a", turns=2, matched_turns=2, shared_turns=3))
        self.assertEqual(matches["d"], dict(source_branch_id="a", turns=3, matched_turns=1, shared_turns=2))

    def test_history_state_or_feedback_miss_in_a_multi_tool_turn_keeps_the_whole_path_private(self):
        for name, change in (("state", dict(change_state=("d", "pwd"))), ("feedback", dict(mismatch=True))):
            with self.subTest(name):
                src = cold(self.root / name, references=REFERENCES, **change)
                meta, _ = load_campaign(compile_campaign(src, None, self.root / (name + "-dag"), from_guide=True))
                info = meta["offline_prefix"]
                self.assertEqual(info["matches"]["d"]["matched_turns"], 0)
                self.assertEqual(info["roots"], [["a", "b", "c"], ["d"]])
                self.assertEqual(info["shared_tools"], 6)

    def test_history_replay_requires_same_shell_state_before_restoring_descendants(self):
        class ChangedShell(GradedBackend):
            async def exec(self, sid, step):
                result = await super().exec(sid, step)
                result["shell_state_id"] = identity("other cwd")
                return result
        src = cold(self.root / "source", references=REFERENCES)
        path = compile_campaign(src, None, self.root / "oracle", from_guide=True)
        backend = ChangedShell()
        result = asyncio.run(Replay(backend, load_campaign(path), clock=Clock()).run({}))
        self.assertFalse(result["replay_equivalent"])
        self.assertIn("shell_state_id", result["first_difference"]["reason"])
        self.assertEqual(backend.calls, ["pwd"])
        self.assertFalse(backend.live or backend.checkpoints)

    def test_history_validates_declared_source_depth_and_commands(self):
        cases = {"prior": dict(references=dict(REFERENCES, b=("d", 1))),
                 "prefix": dict(references=dict(REFERENCES, c=("a", 5))),
                 "digest": dict(references=REFERENCES, bad_digest=True)}
        for reason, changes in cases.items():
            with self.subTest(reason):
                src = cold(self.root / reason, **changes)
                with self.assertRaisesRegex(ValueError, reason):
                    compile_campaign(src, None, self.root / "unused", from_guide=True)
                with self.assertRaisesRegex(ValueError, "from-guide"):
                    compile_campaign(src, POLICY, self.root / "unused")

    def test_guide_cli_uses_only_the_two_frozen_commands(self):
        src = cold(self.root / "guided", guide=dict(prefix=["pwd", "ls"]))
        out = self.root / "oracle"
        args = ["--campaign", str(src), "--from-guide", "--output", str(out)]
        self.assertEqual(main(args), 0)
        meta, events = load_campaign(out / "campaign.json")
        self.assertEqual(meta["offline_prefix"]["allowlist_source"], "guide")
        self.assertEqual(meta["offline_prefix"]["shared_tools"], 6)
        self.assertEqual([e["turn_id"] for e in events if e["kind"] == "SNAPSHOT"], [1])
        with self.assertRaises(SystemExit):
            main(args + ["--allowlist", "policy.json"])
        with self.assertRaisesRegex(ValueError, "guide"):
            compile_campaign(cold(self.root / "unguided"), None, self.root / "unused", from_guide=True)

    def test_faster_peer_waits_for_each_shared_turn_including_the_last(self):
        _, events = self.compile()
        def one(name, kind, turn=None):
            return next(e for e in events if e["branch_id"] == name and e["kind"] == kind
                        and e["turn_id"] == turn)
        for turn in (1, 2):
            peer = one("d", "MODEL_WAIT", turn)
            committed = one("a", "TURN_END", turn)
            self.assertLess(peer["end_ns"], committed["end_ns"])
            if turn == 1:
                self.assertIn(committed["event_id"], one("d", "MODEL_WAIT", 2)["after"])
            else:
                checkpoint = one("a", "SNAPSHOT", 2)
                self.assertIn(committed["event_id"], checkpoint["after"])
                self.assertEqual(set(one("d", "FORK")["after"]), {peer["event_id"], checkpoint["event_id"]})

    def test_one_mismatched_observation_keeps_the_whole_path_private(self):
        meta, events = self.compile(mismatch=True)
        self.assertEqual(meta["offline_prefix"]["shared_tools"], 6)
        self.assertEqual([e["branch_id"] for e in events if e["kind"] == "START"], ["a", "d"])
        self.assertEqual(sum(e["kind"] == "TOOL" and e["branch_id"] == "d" for e in events), 4)

    def test_partial_turn_allowlist_does_not_share_a_later_suffix(self):
        meta, events = self.compile(dict(deterministic=True, allowed_commands=["pwd", "left"]))
        counts = Counter(e["kind"] for e in events)
        self.assertEqual((counts["START"], counts["FORK"], counts["TOOL"]), (4, 0, 16))
        self.assertEqual(meta["offline_prefix"]["shared_tools"], 0)
        self.replay(meta, events)

    def test_rejects_unsafe_inputs_and_missing_owner_dependency(self):
        src = cold(self.root / "fixture", source="fixture")
        with self.assertRaisesRegex(ValueError, "live_llm"):
            compile_campaign(src, POLICY, self.root / "out")
        src = cold(self.root / "live")
        with self.assertRaisesRegex(ValueError, "deterministic"):
            compile_campaign(src, dict(POLICY, deterministic=False), self.root / "out")
        meta, events = self.compile()
        state = TraceState(meta)
        for row in events:
            if row["payload"].get("oracle_prefix_wait"):
                with self.assertRaisesRegex(ValueError, "shared prefix wait"):
                    state.consume(dict(row, after=row["after"][:1]))
                break
            state.consume(row)
        else:
            self.fail("no virtual wait")
