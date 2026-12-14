"""Exercise the offline report with synthetic receipts and a model-free in-memory replay."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from evaluation.rollout.backends import UPSTREAM
from evaluation.rollout.capture_report import (compare_attempt, compare_event, concurrency, incomplete_report, main,
                                               report, strategy_coverage)
from evaluation.rollout.diagnostics import captured_feedback, feedback_change, verifier_summary
from evaluation.rollout.events import Recorder, feedback, identity, load_campaign, observation, semantic_evidence
from evaluation.rollout.matrix import campaign_cases, target_identity
from evaluation.rollout.replay import Replay


def io_receipt():
    return dict(body_direct_io=False, effective=dict(lower_direct_io=False, upper_direct_io=False, damon=True))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


class StrategyCoverageTests(unittest.TestCase):
    def test_verified_initial_state_does_not_hide_missing_request(self):
        events = [dict(kind="START"), dict(kind="TOOL"),
                  dict(kind="MODEL_WAIT", branch_id="pending", payload=dict(
                      attempts=[], admission={"limit": "max_total_tokens"})),
                  dict(kind="TERMINAL", branch_id="pending", payload=dict(terminal_reason="budget_exhausted")),
                  dict(kind="VERIFY", branch_id="pending", payload=dict(task_reward=0))]
        missing = strategy_coverage("cold-grpo", events)
        self.assertEqual(missing["gaps"], ["admission_without_request"])
        self.assertEqual(missing["refused_before_request"], ["pending"])
        events.insert(1, dict(kind="MODEL_WAIT", branch_id="pending", payload=dict(attempts=[{"status": 200}])))
        self.assertTrue(strategy_coverage("cold-grpo", events)["covered"])

    def test_setup_fixture_without_probe_metadata(self):
        meta, events = load_campaign(ROOT / "evaluation/workloads/campaigns/offline-smoke/campaign.json")
        coverage = strategy_coverage(meta["strategy"], events)
        self.assertTrue(coverage["covered"])
        self.assertEqual((coverage["starts"], coverage["snapshots"], coverage["fork_points"],
                          coverage["forks"], coverage["tools"]), (1, 1, 1, 2, 3))
        self.assertEqual(coverage["terminal_reasons"], {"stop": 2})
        self.assertNotIn("marker", json.dumps(coverage))

    def test_missed_setup_and_unbranched_trunk(self):
        events = [dict(kind="START"), dict(kind="TOOL"),
                  dict(kind="SCORE", payload=dict(source="setup_probe", score=0)),
                  dict(kind="TERMINAL", branch_id="b", payload=dict(sample=False, terminal_reason="turn_limit")),
                  dict(kind="VERIFY", branch_id="b", payload=dict(task_reward=1))]
        setup = strategy_coverage("setup-prefix", events)
        self.assertFalse(setup["covered"])
        self.assertEqual(setup["gaps"], ["no_samples", "no_fork"])
        self.assertEqual((setup["setup_probes"], setup["verifications"], setup["verified_samples"]), (1, 1, 0))
        events[-2]["payload"]["sample"] = True
        self.assertEqual(strategy_coverage("branch-uniform", events)["gaps"], ["no_fork"])
        events[-1]["payload"]["task_reward"] = None
        self.assertEqual(strategy_coverage("cold-grpo", events)["gaps"], ["unverified_samples"])

    def test_search_actions_and_empty_search(self):
        events = [dict(kind="START"), dict(kind="START"), dict(kind="TOOL"),
                  dict(kind="SCORE", payload=dict(source="stage_probe", score=1)),
                  dict(kind="SCORE", payload=dict(source="stage_probe", score=0)),
                  dict(kind="SNAPSHOT", payload=dict(purpose="rollout"))]
        self.assertIn("no_samples", strategy_coverage("mcts", events)["gaps"])
        events.extend([dict(kind="FORK", payload=dict(checkpoint_id="s")),
                       dict(kind="TERMINAL", branch_id="child", payload=dict(terminal_reason="depth_limit")),
                       dict(kind="VERIFY", branch_id="child", payload=dict(task_reward=0))])
        beam = strategy_coverage("beam-search", events + [dict(kind="PRUNE"),
                                 dict(kind="SELECT", payload=dict(rule="top-b"))])
        self.assertTrue(beam["covered"])
        self.assertEqual((beam["stage_probes"], beam["pruned"], beam["beam_selections"]), (2, 1, 1))
        events.extend([dict(kind="SELECT", payload=dict(rule="uct")),
                       dict(kind="SCORE", payload=dict(source="backpropagation", score=0))] * 3)
        mcts = strategy_coverage("mcts", events)
        self.assertTrue(mcts["covered"])
        self.assertEqual((mcts["uct_selections"], mcts["backpropagations"]), (3, 3))
        self.assertEqual(strategy_coverage("mcts", events[:-1])["gaps"], ["incomplete_backpropagation"])


class CaptureReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.matrix = self.root / "matrix.json"
        meta, _ = load_campaign(ROOT / "evaluation/workloads/campaigns/offline-smoke/campaign.json")
        meta.update(strategy="cold-grpo", host_id="host")
        target = dict(build_id=meta["build_id"])
        meta["sampling_config_id"] = target_identity(UPSTREAM, target, meta)
        meta["sampling_a_settings"] = dict(a_direct_io=False, a_damon=True)
        rec = Recorder(meta)
        terminals = []
        response = dict(exit_code=0, stdout="", stderr="")
        # Deliberately reuse branch and request names across two independent groups.
        for g, reward in (("one", 1), ("two", 0)):
            def emit(kind, **payload):
                turn = 1 if kind in ("MODEL_WAIT", "TOOL", "TURN_END") else None
                rec.emit(kind, "b", payload, group_id=g, turn_id=turn)
            emit("ARRIVE", arrival_ns=0)
            emit("START")
            emit("MODEL_WAIT", observed_wait_ns=19, request_id="req", call_ids=["call"],
                 attempts=[dict(start_ns=2, end_ns=6, status=429), dict(start_ns=10, end_ns=17, status=200)],
                 backoff_ns=3, queue_ns=2)
            emit("TOOL", command="private input", expected=observation(response), call_id="call")
            emit("TURN_END", call_ids=["call"], continuable=False, history_id="history")
            emit("SCORE", score=1, command="stage")
            emit("TERMINAL", terminal_reason="stop")
            emit("VERIFY", command="verify", task_reward=reward)
            emit("RETIRE")
            terminals.append(dict(group=g, branch="b", terminal_reason="stop", task_reward=reward,
                                  infra_status="ok", path_id="same"))
        meta, events = load_campaign(rec.seal(self.root / "frozen"))
        save(self.root / "measurement/result.json", dict(status="PAUSED", campaign=None))
        save(self.root / "measurement-finished/result.json",
             dict(status="PASS", campaign="frozen/campaign.json", samples=2, terminals=terminals, requests=4,
                  elapsed_ns=rec.now(), backend=UPSTREAM, config_id=meta["sampling_config_id"], host_id="host",
                  workload=meta["task_id"], build_id=meta["build_id"], branch_type=meta["strategy"],
                  estimated_cost_usd=None, successes=1, verified_failures=1, unverified=0,
                  **meta["sampling_a_settings"], **io_receipt()))
        backend = AsyncMock()
        backend.create.side_effect = [1, 2]
        backend.exec.side_effect = lambda vm, step: dict(response, exit_code=int(vm == 2 and step["command"] == "verify"))
        result = asyncio.run(Replay(backend, (meta, events)).run({}))
        cases = campaign_cases(meta, [UPSTREAM], 1, targets={UPSTREAM: target}, host={"name": "host"}, verify=True)
        result.update(cases[0], service_cleanup=dict(verified=True), **io_receipt())
        self.attempt = dict(attempt=1, status="PASS", case=cases[0], result=result)
        self.state = dict(context=dict(campaign=meta), status="PASS", cases=cases, attempts=[self.attempt])
        save(self.matrix, self.state)

    def read(self):
        save(self.matrix, self.state)
        return report(self.root, [self.matrix])["matrices"][0]["attempts"]

    def test_changed_feedback_is_attributed_but_never_accepted(self):
        path = self.root / "frozen/campaign.json"
        meta, events = load_campaign(path)
        text = feedback(dict(exit_code=0, stdout="/proc/376: serving private input", stderr=""))
        for event in events:
            if event["kind"] == "TOOL":
                event["payload"].update(feedback_id=identity(text))
        journal = self.root / "journal.jsonl"
        journal.write_text(json.dumps(dict(operation="feedback_ready", feedback="stale")) + "\n")
        self.assertFalse(captured_feedback(path, events))
        with journal.open("a") as stream:
            stream.write(json.dumps(dict(operation="feedback_ready", feedback=text)))
        backend = AsyncMock()
        backend.exec.return_value = dict(exit_code=0, stdout="/proc/375: serving private input", stderr="")
        replay = Replay(backend, (meta, events), original_feedback=captured_feedback(path, events))
        result = asyncio.run(replay.run({}))
        self.assertEqual(result["status"], "FAIL")
        diff = result["first_difference"]
        self.assertEqual(diff["feedback_change"], dict(available=True, changed_lines=1,
                                                       first_lines=[3], fields=["pid"]))
        self.assertEqual(result["verified_rollouts"], 0)
        self.assertNotIn("private input", json.dumps(result))

    def test_diagnostic_fields_preserve_unexplained_changes(self):
        old = "dr-xr-xr-x 120 root root 0 Dec 12 08:25 proc"
        new = "dr-xr-xr-x 119 root root 0 Dec 12 08:27 proc"
        self.assertEqual(feedback_change(old, new)["fields"], ["links", "ls_time"])
        self.assertIn("other", feedback_change(old, new + "X")["fields"])
        self.assertEqual(feedback_change("378", "376")["fields"], ["integer_line"])
        self.assertEqual(feedback_change(None, new), dict(available=False))
        self.assertEqual(feedback_change("coords {'a', 'z'}", "coords {'z', 'a'}")["fields"], ["coords_order"])
        tcp = "   1: 0100007F:DB8E 0100007F:1388 06 0:0 03:17 0 0 0 0 3 00001234"
        changed = tcp.replace("DB8E", "8A42").replace("03:17", "03:12")
        self.assertEqual(feedback_change(tcp, changed)["fields"], ["local_port", "timer"])

    def test_interruption_summary_keeps_only_the_active_event(self):
        async def run():
            entered = asyncio.Event()
            async def wait(*args):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as exc:
                    exc.rpc_phase = "response_headers"
                    raise
            backend = AsyncMock()
            backend.exec.side_effect = wait
            meta, events = load_campaign(self.root / "frozen/campaign.json")
            replay = Replay(backend, (meta, events), wait="zero")
            task = asyncio.create_task(replay.run({}))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            return replay.failure_diagnostics()
        summary = asyncio.run(run())
        self.assertLess(summary["started_events"], summary["scheduled_events"])
        self.assertTrue(summary["interrupted"])
        for row in summary["interrupted"]:
            self.assertEqual((row["kind"], row["status"], row["rpc_phase"]),
                             ("TOOL", "CANCELLED", "response_headers"))
        self.assertNotIn("private input", json.dumps(summary))

    def test_incomplete_attempt_has_no_scores_or_private_commands(self):
        root = self.root / "incomplete"
        save(root / "measurement/result.json", dict(status="FAIL", error="shell_exited:private input"))
        rows = [dict(operation="tool_intent", branch="b", command="private input"),
                dict(operation="tool_indeterminate", branch="b", elapsed_ns=40, rpc_phase="decode"),
                dict(operation="request_intent", branch="other", request_id="private input")]
        (root / "journal.jsonl").write_text("\n".join(map(json.dumps, rows)))
        data = incomplete_report(root)
        self.assertNotIn("private input", json.dumps(data))
        self.assertNotIn("samples", data)
        self.assertTrue(data["measurements"][0]["shell_exit_reported"])
        self.assertEqual(data["branches"]["b"]["without_receipt"]["tool"], 1)
        self.assertEqual(data["branches"]["other"]["without_receipt"]["request"], 1)
        self.assertEqual(data["interruptions"][0]["rpc_phase"], "decode")
        with self.assertRaisesRegex(ValueError, "sealed"):
            incomplete_report(self.root)

    def test_incomplete_report_spans_clean_pause_and_interrupted_resume(self):
        root = self.root / "resuming"
        save(root / "measurement/result.json", dict(status="PAUSED"))
        rows = [dict(operation="clock_segment", start_ns=0),
                dict(operation="tool_intent", branch="g0-r1"),
                dict(operation="tool_returned", branch="g0-r1"),
                dict(operation="groups_committed", state_id="private-marker")]
        journal = root / "journal.jsonl"
        journal.write_text("".join(json.dumps(row) + "\n" for row in rows))
        paused = incomplete_report(root)
        self.assertEqual(set(paused["branches"]), {"g0-r1"})
        self.assertEqual(paused["branches"]["g0-r1"]["without_receipt"]["tool"], 0)
        with journal.open("a") as stream:
            for row in (dict(operation="clock_segment", start_ns=50),
                        dict(operation="request_intent", branch="g1-r1")):
                stream.write(json.dumps(row) + "\n")
        interrupted = incomplete_report(root)
        self.assertEqual(set(interrupted["branches"]), {"g0-r1", "g1-r1"})
        self.assertEqual(interrupted["branches"]["g1-r1"]["without_receipt"]["request"], 1)
        self.assertNotIn("private-marker", json.dumps(interrupted))

    def test_verifier_summary_does_not_join_truncated_lines(self):
        row = dict(exit_code=1, stdout="first line\n12 failed in 5.03s\n", stderr="")
        self.assertEqual(verifier_summary(row)["pytest"], {"failed": 12})
        self.assertNotIn("pytest", verifier_summary(dict(row, stdout_truncated=True)))
        out = verifier_summary(dict(row, stdout="x" * 90 + "\n3 failed, 9 passed in 7.11s",
                                    stdout_bytes=20000, stdout_truncated=True))
        self.assertEqual(out["pytest"], {"failed": 3, "passed": 9})
        self.assertEqual(out["stdout_bytes"], 20000)

    def test_summary_keeps_repeated_branch_ids_separate_without_commands(self):
        output = StringIO()
        with redirect_stdout(output):
            main(["--capture", str(self.root), "--summary"])
        self.assertNotIn("private input", output.getvalue())
        summary = json.loads(output.getvalue())
        self.assertEqual(summary["successes"], 1)
        for group, reward in (("one", 1), ("two", 0)):
            branch = summary["groups"][group]["b"]
            self.assertEqual((branch["task_reward"], branch["tools"]), (reward, 1))

    def test_summary_is_stdout_only_and_full_reports_require_output(self):
        for options in (["--summary", "--output", str(self.root / "unused")],
                        ["--matrix", str(self.matrix)], ["--incomplete"]):
            with self.subTest(options=options), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main(["--capture", str(self.root), *options])

    def test_round_trip_and_cost_coverage(self):
        self.attempt["result"].update(memory_peak_bytes=4096, memory_gib_seconds=0.25,
                                      host_total_cpu=dict(complete=True, usage_usec=42),
                                      io_delta=dict(rbytes=123, wbytes=456))
        for name in ("feedback_policy", "strict_equivalent", "normalized_event_ids"):
            self.attempt["result"].pop(name, None)
        save(self.matrix, self.state)
        output = self.root / "output.json"
        main(["--capture", str(self.root), "--matrix", str(self.matrix), "--output", str(output)])
        self.assertNotIn("private input", output.read_text())
        data = json.loads(output.read_text())
        self.assertTrue(data["synthetic"])
        self.assertTrue(data["capture"]["strategy_covered"])
        for name, reward in (("one", 1), ("two", 0)):
            coverage = data["capture"]["groups"][name]["coverage"]
            self.assertTrue(coverage["covered"])
            self.assertEqual((coverage["tools"], coverage["verified_samples"], coverage["successful_samples"]),
                             (1, 1, reward))
        stats = data["capture"]["model"]
        self.assertEqual((stats["requests"], stats["retries"], stats["inflight"]["peak"]), (4, 2, 2))
        self.assertIsNone(stats["estimated_cost_usd"])
        self.assertEqual(stats["wait_components"], dict(request_ns=22, processing_ns=6, backoff_ns=6, queue_ns=4))
        replay = data["matrices"][0]["attempts"][0]
        self.assertEqual(replay["host_resources"], dict(memory_peak_bytes=4096, memory_gib_seconds=0.25,
                                                       host_cpu_usec=42, rbytes=123, wbytes=456))
        self.assertIsNone(stats["peak_completion_tokens"])
        self.assertIn("tool_wall_ns", replay["timing"])
        self.assertEqual(replay["feedback_policy"], "strict")
        self.assertEqual(replay["strict_reproduced"], 2)
        self.assertTrue(replay["strict_equivalent"])
        self.assertEqual(replay["reproduced_fraction"], 1)
        self.assertEqual(replay["verified_failures"], 1)
        self.assertIsNone(replay["first_difference"])
        self.assertEqual(replay["groups"]["two"]["branches"]["b"]["task_reward"], 0)
        self.assertEqual(concurrency([(0, 4), (4, 10)], 10)["peak"], 1)

    def test_disagreement_and_retry_are_both_retained(self):
        failed = deepcopy(self.attempt)
        failed["status"] = failed["result"]["status"] = "FAIL"
        failed["result"]["replay_equivalent"] = False
        row = next(e for e in failed["result"]["events"] if e["kind"] == "TOOL")
        row.update(status="DIVERGED", reason="private input")
        row["observed"]["exit_code"] = 9
        self.attempt["attempt"] = 2
        self.state["attempts"].insert(0, failed)
        a, b = self.read()
        self.assertEqual(a["first_difference"]["different"], ["exit_code"])
        self.assertEqual(a["first_difference"]["group_id"], "one")
        self.assertNotIn("private input", json.dumps(a))
        self.assertEqual([a["reproduced_fraction"], b["reproduced_fraction"]], [0.5, 1])
        self.assertEqual(a["strict_reproduced_fraction"], 0.5)

    def test_execution_report_recomputes_feedback_and_preserves_scores(self):
        result = self.attempt["result"]
        self.attempt["case"]["tool_check"] = "execution"
        result.update(tool_check="execution", planned_tools=2, returned_tools=2)
        tool = next(e for e in result["events"] if e["kind"] == "TOOL")
        tool.pop("strict_match", None)  # older receipts lack the precomputed flag
        tool["observed"]["stdout_visible"] = "0" * 64
        replay, = self.read()
        self.assertEqual(replay["different_tool_ids"], [tool["event_id"]])
        self.assertFalse(replay["strict_equivalent"])
        self.assertTrue(replay["replay_equivalent"])
        self.assertEqual((replay["reproduced"], replay["strict_reproduced"]), (2, 1))
        self.assertEqual((replay["verified_successes"], replay["verified_failures"]), (1, 1))
        tool["observed"]["exit_code"] = 3
        replay, = self.read()
        self.assertFalse(replay["replay_equivalent"])
        self.assertEqual(replay["first_difference"]["actual_exit"], 3)

    def test_deferred_grading_and_infrastructure_failure(self):
        r = self.attempt["result"]
        self.attempt["case"]["verify"] = False
        for t in r["terminal"]:
            t["task_reward"] = None
        for e in r["events"]:
            if e["kind"] == "VERIFY":
                e.pop("task_reward")
                e["verification"] = "deferred"
        r.update(verified_rollouts=0, successful_rollouts=0)
        self.state["attempts"].append(dict(case=self.attempt["case"], status="FAIL", attempt=2,
                                           result=dict(status="FAIL", error="private input")))
        a, b = self.read()
        self.assertEqual(a["unverified"], 2)
        self.assertEqual(a["reproduced"], 0)
        self.assertEqual(a["strict_reproduced"], 0)
        self.assertEqual(a["verified_failures"], 0)
        self.assertIsNone(a["first_difference"])
        self.assertEqual(b["unverified"], 2)
        self.assertEqual(b["first_difference"]["status"], "MISSING")
        self.assertTrue(all(n is None for n in b["host_resources"].values()))
        self.assertIsNone(b["timing"]["allocation_to_retire"])

    def test_reject_wrong_capture_or_replay_settings(self):
        self.attempt["result"]["effective"]["damon"] = False
        with self.assertRaisesRegex(ValueError, "readback"):
            self.read()
        self.attempt["result"]["effective"]["damon"] = True
        path = self.root / "measurement-finished/result.json"
        save(path, dict(json.loads(path.read_text()), a_direct_io=True))
        with self.assertRaisesRegex(ValueError, "different capture A"):
            self.read()

    def test_reject_mixed_evidence(self):
        self.attempt["result"]["events"][0]["group_id"] = "other"
        with self.assertRaisesRegex(ValueError, "foreign replay"):
            self.read()
        self.state["context"]["campaign"]["source"] = "live_llm"
        with self.assertRaisesRegex(ValueError, "different frozen"):
            self.read()

    def test_normalization_is_inherited_from_the_selected_snapshot(self):
        meta = self.state["context"]["campaign"]
        meta.update(feedback_policy="shell-v1", strategy="setup-prefix")
        meta["budgets"]["max_snapshots"] = 2
        rec = Recorder(meta)
        reply = dict(exit_code=0, stdout="PID 123\n", stderr="")
        rec.emit("ARRIVE", "root", dict(arrival_ns=0))
        rec.emit("START", "root", {})

        def fork(child, parent, turn):
            rec.emit("FORK", child, dict(checkpoint_id=parent, parent_branch_id=parent,
                                         parent_turn_id=turn, history_id=parent))

        for turn, b in enumerate(("root", "child"), 1):
            if b == "child":
                fork(b, "root", 1)
            rec.emit("MODEL_WAIT", b, dict(request_id=b, call_ids=[b], attempts=[], observed_wait_ns=0), turn_id=turn)
            rec.emit("TOOL", b, dict(command=b, call_id=b, expected=observation(reply),
                                     feedback_id=identity(feedback(reply)), **semantic_evidence(reply, 4096)),
                     turn_id=turn)
            rec.emit("TURN_END", b, dict(history_id=b, call_ids=[b], continuable=True), turn_id=turn)
            rec.emit("SNAPSHOT", b, dict(checkpoint_id=b, history_id=b, purpose="rollout"), turn_id=turn)
            rec.emit("RETIRE", b, {})
        for b, parent, turn in (("leaf", "child", 2), ("sibling", "root", 1)):
            fork(b, parent, turn)
            rec.emit("MODEL_WAIT", b, dict(request_id=b, call_ids=[], attempts=[], observed_wait_ns=0), turn_id=turn+1)
            rec.emit("TURN_END", b, dict(history_id=b, call_ids=[], continuable=False), turn_id=turn+1)
            rec.emit("TERMINAL", b, dict(terminal_reason="stop"))
            rec.emit("VERIFY", b, dict(command="verify", task_reward=1))
            rec.emit("RETIRE", b, {})
        for b in ("child", "root"):
            rec.emit("RELEASE", b, dict(checkpoint_id=b))
        meta, events = load_campaign(rec.seal(self.root / "fork"))
        case, = campaign_cases(meta, [UPSTREAM], 1, host={"name": "host"}, verify=True,
                               targets={UPSTREAM: dict(build_id=meta["build_id"])})
        branches = {b: dict(sample=b in ("leaf", "sibling")) for b in ("root", "child", "leaf", "sibling")}
        capture = dict(groups=dict(g0=dict(branches=branches)), max_tool_output_bytes=4096)
        backend = AsyncMock()
        backend.exec.side_effect = lambda vm, step: dict(reply, stdout="PID 9\n") if step["command"] == "child" else reply
        result = asyncio.run(Replay(backend, (meta, events)).run({}))
        result.update(case, service_cleanup=dict(verified=True), **io_receipt())
        attempt = dict(case=case, attempt=1, status=result["status"], result=result)
        data = compare_attempt(attempt, events, capture, "shell-v1")
        self.assertTrue(data["replay_equivalent"])
        self.assertFalse(data["strict_equivalent"])
        self.assertIsNone(data["first_difference"])
        self.assertEqual(data["first_strict_difference"]["branch_id"], "child")
        self.assertEqual((data["reproduced"], data["strict_reproduced"]), (2, 1))
        paths = data["groups"]["g0"]["branches"]
        self.assertEqual(paths["leaf"]["normalized_event_ids"], result["normalized_event_ids"])
        self.assertTrue(paths["sibling"]["strict_reproduced"])
        self.assertFalse(paths["leaf"]["strict_reproduced"])
        row = next(r for r in result["events"] if r.get("normalized_fields"))
        row["semantic_feedback_id"] = "wrong"
        bad = compare_attempt(attempt, events, capture, "shell-v1")
        self.assertEqual(bad["reproduced_fraction"], 0.5)
        self.assertFalse(bad["normalization_receipt_consistent"])
        self.assertEqual(bad["groups"]["g0"]["branches"]["leaf"]["first_difference"]["branch_id"], "child")

    def test_tolerance_requires_declared_feedback_and_preserves_exit_and_clipping(self):
        evidence = dict(normalized_fields=["service_pid"], semantic_feedback_id="normalized")
        expected = observation(dict(exit_code=0, stdout="PID 9\n", stderr=""))
        event = dict(kind="TOOL", payload=dict(expected=expected, feedback_id="original", **evidence))
        row = dict(status="PASS", observed=dict(expected, stdout_visible="changed"), feedback_id="different",
                   strict_match=False, semantic_match=True, **evidence)
        self.assertEqual(compare_event(event, row, {}, "recorded")["status"], "DIVERGED")
        def compare():
            return compare_event(event, row, {}, "recorded", "shell-v1", limit=2)["status"]

        self.assertEqual(compare(), "DIVERGED")
        row["normalized_fields"] = ["ls_mtime"]
        self.assertEqual(compare(), "DIVERGED")
        event["payload"]["normalized_fields"] = ["ls_mtime"]
        self.assertEqual(compare(), "PASS")
        for name, value in (("exit_code", 1), ("signal", 9), ("timed_out", True), ("stdout_bytes", 7),
                            ("stdout_truncated", True)):
            row["observed"][name] = value
            self.assertEqual(compare(), "DIVERGED")
            row["observed"][name] = expected[name]


if __name__ == "__main__":
    unittest.main()
