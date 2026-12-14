"""Exercise scheduling and failure isolation without a model, registry or VM."""
import asyncio
from collections import Counter
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parents[1] / "scripts")]
from evaluation.rollout.replay.cluster import ClusterReplay, load_mix
from evaluation.rollout.events import Recorder, load_campaign, observation
from evaluation.rollout.matrix import campaign_workload
from run_evaluation_matrix import main

SMOKE = ROOT / "evaluation/workloads/campaigns/offline-smoke/campaign.json"


def cold(directory, name, *, chained=False, branches=1):
    meta, _ = load_campaign(SMOKE)
    meta.update(campaign_id=name, task_id=name, strategy="cold-grpo", group_size=branches,
                resources=dict(memory_mib=1024, vcpu=1), env=dict(NAME=name), cwd="/home/" + name)
    meta["budgets"].update(max_live_vms=1)
    recorder = Recorder(meta)
    after = []
    for gid in (["g0", "g1"] if chained else ["g0"]):
        done = []
        for i in range(branches):
            def emit(kind, payload, **kw):
                return recorder.emit(kind, f"r{i}", payload, group_id=gid, **kw)
            emit("ARRIVE", dict(arrival_ns=500 + i * 100), after=after)
            emit("START", {})
            emit("MODEL_WAIT", dict(observed_wait_ns=30, attempts=[], request_id=f"q{i}", call_ids=["a"]),
                 turn_id=1)
            emit("TOOL", dict(call_id="a", command="  echo $NAME\n",
                              expected=observation(dict(exit_code=0, stdout=name, stderr=""))), turn_id=1)
            emit("TURN_END", dict(call_ids=["a"], history_id="history", continuable=False), turn_id=1)
            emit("TERMINAL", dict(terminal_reason="stop"))
            emit("VERIFY", dict(command="true", task_reward=1))
            done.append(emit("RETIRE", {})["event_id"])
        after = done
    return recorder.seal(directory / name)


def beam(directory, name):
    meta, _ = load_campaign(SMOKE)
    meta.update(campaign_id=name, strategy="beam-search")
    recorder = Recorder(meta)
    scored = []
    for branch in ("a", "b"):
        recorder.emit("ARRIVE", branch, dict(arrival_ns=0))
        recorder.emit("START", branch, {})
        recorder.emit("MODEL_WAIT", branch, dict(observed_wait_ns=0, attempts=[], request_id=branch, call_ids=[]),
                      turn_id=1)
        recorder.emit("TURN_END", branch, dict(call_ids=[], history_id=branch, continuable=False), turn_id=1)
        scored.append(recorder.emit("SCORE", branch, dict(score=0))["event_id"])
    recorder.emit("PRUNE", "a", dict(rule="top-b"), after=scored)
    recorder.emit("RETIRE", "a", {})
    recorder.emit("SELECT", "b", dict(rule="top-b"), after=scored)
    recorder.emit("TERMINAL", "b", dict(terminal_reason="stop"))
    recorder.emit("RETIRE", "b", {})
    return recorder.seal(directory / name)


class Backend:
    def __init__(self):
        self.live, self.snapshots = {}, {}
        self.peak, self.serial = 0, 0
        self.fail, self.hold = None, None
        self.entered = asyncio.Event()
        self.commands = []
        self.peak_per_task = Counter()

    async def create(self, workload):
        self.serial += 1
        self.live[self.serial] = workload
        self.peak = max(self.peak, len(self.live))
        self.peak_per_task |= Counter(w["spec"]["task_id"] for w in self.live.values())
        return self.serial

    async def exec(self, sid, step):
        w = self.live[sid]
        name, cmd = w["spec"]["task_id"], step["command"]
        self.commands.append((name, cmd))
        if name == self.hold:
            self.entered.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)
        stdout = ""
        if cmd == "  echo $NAME\n":
            assert w["cwd"] == "/home/" + name and step["persistent"]
            stdout = w["env"]["NAME"] if self.fail != name else "wrong"
        elif cmd.startswith("exec 8"):
            stdout = "parent alpha\n"
        elif cmd.startswith("read -r next"):
            stdout = "parent beta\n"
        return dict(exit_code=0, stdout=stdout, stderr="", tool_wall_ns=10)

    async def delete(self, sid):
        del self.live[sid]

    async def snapshot(self, sid):
        self.snapshots[sid] = self.live[sid]
        return sid

    async def fork(self, checkpoint):
        return await self.create(self.snapshots[checkpoint])

    async def delete_snapshot(self, checkpoint):
        del self.snapshots[checkpoint]


class Clock:
    def __init__(self):
        self.t = 0

    def now(self):
        return self.t

    async def until(self, deadline):
        self.t = max(self.t, deadline)


class ClusterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cold(self.root, "alpha", chained=True)
        cold(self.root, "beta", branches=2)
        self.table = dict(arrival_source="synthetic", max_live_vms=2, max_active_groups=2,
                          groups=[dict(campaign="alpha/campaign.json", group_id="g0", arrival_ns=0),
                                  dict(campaign="beta/campaign.json", group_id="g0", arrival_ns=0)])
        self.backend = Backend()

    def load(self, **overrides):
        path = self.root / "mix.json"
        path.write_text(json.dumps(dict(self.table, **overrides)))
        return load_mix(path)

    def run_mix(self, mix, **kwargs):
        workloads = [campaign_workload(m) for m, _ in mix.campaigns]
        plan = mix.plan(workloads)
        return ClusterReplay(self.backend, mix, **kwargs).run(workloads[0], plan)

    async def test_distinct_inputs_shared_ids_and_vm_limits(self):
        mix = self.load()
        frozen = copy.deepcopy(mix.campaigns)
        result = await self.run_mix(mix)
        self.assertEqual(result["status"], "PASS", result["first_difference"])
        self.assertEqual(mix.campaigns, frozen)
        self.assertEqual(self.backend.peak, result["peak_live_vms"])
        self.assertEqual(result["peak_active_groups"], 2)
        self.assertEqual(self.backend.peak_per_task, {"alpha": 1, "beta": 1})
        self.assertEqual(result["completed_rollouts"], 3)
        self.assertEqual(result["successful_rollouts"], 3)
        self.assertEqual(result["timing"]["wait_requested_ns"], 90)
        self.assertEqual(result["schedule"]["task_proportions"], dict(alpha=0.5, beta=0.5))
        self.assertEqual(len({r["run_id"] for r in result["events"] if r["event_id"] == "e0"}), 2)
        self.assertTrue(all(r["group_id"] == "g0" for r in result["events"]))
        self.assertEqual(len(result["events"]), sum(len(rows) for _, rows in mix.campaigns))
        self.assertFalse(self.backend.live)
        self.backend = Backend()
        capped = await self.run_mix(self.load(max_live_vms=1))
        self.assertEqual(capped["peak_live_vms"], 1)
        self.assertEqual(self.backend.peak, 1)
        self.assertGreater(capped["timing"]["vm_queue_ns"], 0)

    async def test_mixed_strategy_and_terminal_accounting(self):
        self.table["groups"][1].update(campaign=str(SMOKE), arrival_ns=500)
        mix = self.load(max_active_groups=1)
        self.assertEqual(mix.timing(), dict(wait_ns=17_000_000_030, critical_path_ns=12_000_000_500))
        result = await self.run_mix(mix, wait="zero", verify=False)
        self.assertEqual(result["status"], "PASS", result["first_difference"])
        self.assertEqual(result["peak_active_groups"], 1)
        self.assertEqual(result["expected_rollouts"], 3)
        self.assertEqual(result["verified_rollouts"], 0)
        self.assertEqual(result["timing"]["wait_requested_ns"], 0)
        self.assertEqual(len(result["snapshot_lifetimes"]), 1)
        self.assertEqual({g["strategy"] for g in result["groups"].values()}, {"cold-grpo", "setup-prefix"})
        self.assertEqual(result["last_terminal_ns"], max(r["end_ns"] for r in result["terminal"]))
        self.assertLessEqual(result["last_terminal_ns"], result["elapsed_ns"])
        self.assertFalse(self.backend.live or self.backend.snapshots)
        json.dumps(result)

    async def test_arrival_offsets_and_prior_group_release(self):
        self.table["groups"][1].update(campaign="alpha/campaign.json", group_id="g1")
        mix = self.load()
        result = await self.run_mix(mix, clock=Clock())
        first, second = result["groups"].values()
        self.assertEqual(second["admitted_ns"], first["released_ns"])
        self.assertEqual(second["queue_ns"], 30)
        self.assertEqual(result["elapsed_ns"], 60)
        self.assertEqual(mix.timing()["critical_path_ns"], 60)
        self.assertEqual(mix.campaigns[1][1][0]["after"], ["e7"])
        self.assertEqual(result["events"][8]["event_id"], "e8")
        self.assertEqual(result["schedule"]["task_proportions"], {"alpha": 1.0})
        self.table["groups"][1].update(campaign="beta/campaign.json", group_id="g0", arrival_ns=1000)
        mix = self.load()
        self.assertEqual(mix.timing("zero")["critical_path_ns"], 1100)
        result = await self.run_mix(mix, clock=Clock(), wait="zero")
        arrivals = [r["end_ns"] for r in result["events"] if r["campaign_id"] == "beta" and r["kind"] == "ARRIVE"]
        self.assertEqual(arrivals, [1000, 1100])

    async def test_beam_admission_does_not_deadlock_at_score_barriers(self):
        for row, name in zip(self.table["groups"], ("left", "right")):
            row["campaign"] = str(beam(self.root, name))
        with self.assertRaisesRegex(ValueError, "insufficient VM slots"):
            self.load(max_live_vms=1)
        mix = self.load()
        result = await asyncio.wait_for(self.run_mix(mix, verify=False), 1)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["peak_live_vms"], 2)
        self.assertEqual(result["peak_active_groups"], 1)
        self.assertEqual(result["expected_rollouts"], 2)
        self.assertEqual(result["completed_rollouts"], 2)
        self.assertFalse(self.backend.live)

    async def test_divergence_preserves_unrelated_group(self):
        self.backend.fail = "alpha"
        result = await self.run_mix(self.load(), wait="zero")
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["infra_status"], "ok")
        self.assertEqual(result["first_difference"]["campaign_id"], "alpha")
        self.assertEqual(result["completed_rollouts"], 2)
        self.assertEqual(result["expected_rollouts"], 3)
        self.assertFalse(self.backend.live)

    async def test_cancel_while_queued(self):
        self.backend.hold = "alpha"
        task = asyncio.create_task(self.run_mix(self.load(max_live_vms=1)))
        await asyncio.wait_for(self.backend.entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.backend.live)

    def test_invalid_table_and_workloads_fail_before_admission(self):
        a, b = self.table["groups"]
        for override in (dict(max_active_groups=0), dict(max_live_vms=True), dict(arrival_source="unknown"),
                         dict(groups=[a, a]), dict(groups=[b, dict(a, group_id="g1")]),
                         dict(groups=[dict(a, arrival_ns=9), b]), dict(groups=[a, dict(b, group_id="g9")]),
                         dict(groups=[a, dict(b, arrival_ns=-1)]), dict(groups=[a, dict(b, strategy="mcts")])):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.load(**override)
        mix = self.load()
        with self.assertRaisesRegex(ValueError, "workload differs"):
            mix.plan([campaign_workload(m) for m, _ in reversed(mix.campaigns)])
        with (self.root / "beta/events.jsonl").open("ab") as f:
            f.write(b"\n")
        with self.assertRaisesRegex(ValueError, "frozen events changed"):
            self.load()

    def test_matrix_dry_run_pins_each_group_and_schedule(self):
        def plan():
            mix = self.load()
            output = self.root / "planned"
            self.assertEqual(main(["--cluster-mix", str(self.root / "mix.json"),
                                   "--output", str(output), "--backends", "agentenv-upstream"]), 0)
            record = json.loads((output / "plan.json").read_text())
            self.assertEqual(record["execution"], "NOT_EXECUTED")
            self.assertEqual(record["campaign"], mix.describe())
            self.assertEqual(record["timing"], mix.timing())
            case, = record["cases"]
            self.assertEqual(case["rollout"], "cluster-mix")
            self.assertEqual(case["workloads"], ["alpha", "beta"])
            return case
        first = plan()
        self.table["groups"][1].update(arrival_ns=10)
        second = plan()
        self.assertEqual(first["events_sha256"], second["events_sha256"])
        self.assertNotEqual(first["case_id"], second["case_id"])
