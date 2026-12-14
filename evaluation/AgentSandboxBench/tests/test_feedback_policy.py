"""Exercise the frozen feedback contract with a single in-memory tool call."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from evaluation.rollout.backends import UPSTREAM
from evaluation.rollout.events import Recorder, feedback, identity, load_campaign, observation, semantic_evidence
from evaluation.rollout.replay import Replay

LS = "-rw-r--r-- 1 root root 32 Jan  1 12:34 long-filename-invisible.txt\n"
PID = "Started pid: 5678: ready\n"
PYTEST = "==== 2 passed, 1 skipped in 0.09s ====\n"


def output(stdout="", stderr="", **extra):
    return dict(dict(exit_code=0, stdout=stdout, stderr=stderr), **extra)


def record(expected, policy="shell-v1", *, limit=4096, declare=True, override=None):
    meta = dict(backend=UPSTREAM, build_id="fixture", source="fixture", task_id="sample",
                campaign_id="feedback", strategy="cold-grpo", resources=dict(memory_mib=512, vcpu=1),
                image=dict(reference="fixture", digest_type="manifest", digest="sha256:" + "0" * 64),
                budgets=dict(max_tools=1, max_turns=1, max_live_vms=1, max_snapshots=0, max_tool_output_bytes=limit))
    if policy is not None:
        meta["feedback_policy"] = policy
    rec = Recorder(meta)
    rec.emit("ARRIVE", "b", dict(arrival_ns=0))
    rec.emit("START", "b", {})
    rec.emit("MODEL_WAIT", "b", dict(request_id="req", observed_wait_ns=0, attempts=[], call_ids=["c"]), turn_id=1)
    p = dict(command="original command", call_id="c", expected=observation(expected),
             feedback_id=identity(feedback(expected, limit)))
    if declare:
        p.update(semantic_evidence(expected, limit))
    rec.emit("TOOL", "b", dict(p, **(override or {})), turn_id=1)
    rec.emit("TURN_END", "b", dict(history_id="end", call_ids=["c"], continuable=False), turn_id=1)
    rec.emit("TERMINAL", "b", dict(terminal_reason="stop"))
    rec.emit("RETIRE", "b", {})
    with tempfile.TemporaryDirectory() as directory:
        return load_campaign(rec.seal(directory))


def replay(expected, observed, **options):
    campaign = record(expected, **options)
    backend = AsyncMock()
    backend.create.return_value = "vm"
    backend.exec.return_value = observed
    result = asyncio.run(Replay(backend, campaign, verify=False).run({}))
    backend.exec.assert_awaited_once_with("vm", dict(command="original command", timeout=180, persistent=True,
                                                     output_limit=options.get("limit", 4096)))
    backend.delete.assert_awaited_once_with("vm")
    return result, next(e for e in result["events"] if e["kind"] == "TOOL")


class FeedbackPolicyTests(unittest.TestCase):
    def assert_diverged(self, expected, observed, **options):
        result, tool = replay(expected, observed, **options)
        self.assertFalse(result["replay_equivalent"])
        self.assertEqual(result["first_difference"]["event_id"], tool["event_id"])
        self.assertEqual(tool["status"], "DIVERGED")
        self.assertFalse(tool["semantic_match"])
        self.assertEqual(result["normalized_event_ids"], [])
        self.assertEqual([r["status"] for r in result["events"][-3:]], ["BLOCKED", "BLOCKED", "PASS"])
        self.assertEqual((result["expected_rollouts"], result["completed_rollouts"]), (1, 0))

    def test_declared_volatile_fields_preserve_original_feedback(self):
        expected = output(LS + PID + "PID 13\n", PYTEST)
        actual = output(LS.replace("Jan  1 12:34", "Dec 12 00:01") + PID.replace("5678", "9") + "PID 7\n",
                        PYTEST.replace("0.09", "13.12"))
        result, tool = replay(expected, actual)
        self.assertTrue(result["replay_equivalent"])
        self.assertFalse(result["strict_equivalent"])
        self.assertEqual(result["normalized_event_ids"], [tool["event_id"]])
        self.assertEqual(tool["normalized_fields"], ["ls_mtime", "pytest_elapsed", "service_pid"])
        self.assertTrue(tool["semantic_match"])
        self.assertFalse(tool["strict_match"])
        self.assertEqual(tool["observed"], observation(actual))
        self.assertEqual(tool["feedback_id"], identity(feedback(actual)))
        self.assertNotEqual(tool["feedback_id"], identity(feedback(expected)))
        self.assertEqual(tool["semantic_feedback_id"], semantic_evidence(expected, 4096)["semantic_feedback_id"])
        exact, row = replay(expected, expected)
        self.assertTrue(exact["strict_equivalent"] and row["strict_match"])
        self.assertEqual(exact["normalized_event_ids"], [])

    def test_only_standalone_lines_and_only_declared_spans(self):
        for line in ("PID 0", "result 123", "2026-01-01 12:34", "assert elapsed in 1.2s",
                     "data " + LS, "prefix " + PID, PYTEST.strip() + " unexpected", LS.replace("12:34", "24:99")):
            with self.subTest(line=line):
                self.assertEqual(semantic_evidence(output(line), 4096), {})
        for before, after in ((LS, LS.replace("32 ", "33 ")), (LS, LS.replace(".txt", ".log")),
                              (LS, LS.replace("-rw", "-r-")), (PID, PID.replace("ready", "failed")),
                              (PYTEST, PYTEST.replace("2 passed", "1 passed"))):
            with self.subTest(after=after):
                self.assert_diverged(output(before), output(after))

    def test_strict_and_malformed_declarations(self):
        original, changed = output(PID), output(PID.replace("5678", "10"))
        for policy in (None, "strict"):
            with self.assertRaisesRegex(ValueError, "normalization"):
                record(original, policy)
        with self.assertRaisesRegex(ValueError, "feedback policy"):
            record(original, "loose")
        for override in (dict(normalized_fields=[]), dict(normalized_fields=["other"]),
                         dict(normalized_fields=["service_pid", "service_pid"]), dict(feedback_id=None),
                         dict(semantic_feedback_id="invalid")):
            with self.assertRaisesRegex(ValueError, "normalization"):
                record(original, override=override)
        for policy in (None, "strict", "shell-v1"):
            self.assert_diverged(original, changed, policy=policy, declare=False)
        self.assert_diverged(original, changed, override=dict(semantic_feedback_id="0" * 64))

    def test_changed_status_never_normalizes(self):
        for extra in (dict(exit_code=1), dict(signal=9), dict(timed_out=True), dict(stdout_truncated=True)):
            with self.subTest(extra=extra):
                self.assert_diverged(output(LS), output(LS.replace("12:34", "13:33"), **extra))

    def test_clipping_preserves_only_complete_equal_width_ls_lines(self):
        changed = LS.replace("12:34", "12:40")
        filler = "x" * 220 + "\n"
        for before, after in ((LS + filler, changed + filler), (filler + LS, filler + changed)):
            result, tool = replay(output(before), output(after), limit=240)
            self.assertTrue(result["replay_equivalent"])
            self.assertEqual(tool["normalized_fields"], ["ls_mtime"])
            self.assertNotEqual(feedback(output(before), 144), feedback(output(after), 144))
            self.assert_diverged(output(before), output(after), limit=144)
        for line in (PID, PYTEST):
            self.assertEqual(semantic_evidence(output(line + filler), 240), {})
        narrow = LS.replace("Jan  1", "Jan 1")
        self.assert_diverged(output(LS + narrow + filler), output(narrow + LS + filler), limit=360)
        clipped = output(LS + filler, stdout_bytes=5000, stdout_truncated=True)
        self.assert_diverged(clipped, dict(clipped, stdout=changed + filler, stdout_bytes=5001), limit=240)

    def test_visible_boundaries_count_bytes_and_exclude_a_join_inside_a_line(self):
        # A multibyte prefix moves part of the filename outside the visible head.
        text = "测" * 14 + "\n" + LS + "x" * 220
        self.assertIn("12:34", feedback(output(text), 240))
        self.assertNotIn("invisible", feedback(output(text), 240))
        self.assertEqual(semantic_evidence(output(text), 240), {})
        # The guest concatenates two 2048-byte fragments. Padding stderr puts
        # the controller's separate cut far beyond that apparent stdout line.
        joined = ("a" * 1999 + "\n" + LS).ljust(4096, "x")
        result = output(joined, "b" * 4096, stdout_truncated=True, stdout_bytes=7000)
        self.assertEqual(feedback(result, 18000).count(LS), 1)
        self.assertEqual(semantic_evidence(result, 18000), {})
        self.assert_diverged(result, dict(result, stdout=joined.replace("12:34", "12:40")), limit=18000)


if __name__ == "__main__":
    unittest.main()
