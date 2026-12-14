"""Exercise real asyncio overlap and the recorded Beam barriers without a VM or API."""
import asyncio

import pytest

from common import ROOT
from live_sample_rollouts import metadata
from model_client import Provider, provider_config
from sampling import Sampler, budgets
from scripted_provider import mock_response
from task_inputs import admit
from test_sampling_v2 import Backend, Response
from evaluation.rollout.events import TraceState, load_campaign
from evaluation.rollout.replay import Replay


class TrackedBackend(Backend):
    def __init__(self, limit, reverse=False):
        super().__init__()
        self.limit = limit
        self.second = asyncio.Event() if reverse else None
        self.peak_vms = self.peak_snapshots = self.peak_tools = self.active = 0

    async def create(self, workload):
        sid = await super().create(workload)
        self.peak_vms = max(self.peak_vms, len(self.live))
        return sid

    async def snapshot(self, sid):
        snap = await super().snapshot(sid)
        self.peak_snapshots = max(self.peak_snapshots, len(self.snapshots))
        return snap

    async def exec(self, sid, step):
        if step["command"] != "step":
            assert step.get("output_limit", 4096) == 4096
            return await super().exec(sid, step)
        assert step["output_limit"] == self.limit
        self.active += 1
        self.peak_tools = max(self.peak_tools, self.active)
        await asyncio.sleep(0)
        if self.second and sid == 1:
            await self.second.wait()
        if self.second and sid == 2:
            self.second.set()
        self.active -= 1
        return await super().exec(sid, step)


async def search(path, *, reverse=False, early=False, **overrides):
    contract = admit(ROOT / "tasks/reshard-c4-data", "beam-search")
    contract["manifest"]["execution"]["stage_probe"] = "stage"
    contract["verify"] = dict(command="verify", timeout=30)
    limits = budgets("beam-search", dict(depth=2, width=1, fanout=2, max_live_vms=2) | overrides)
    cfg = provider_config()
    meta = metadata("waves", "beam-search", limits, cfg, contract, "fixture-build")
    meta["source"] = "fixture"

    async def respond(payload):
        nonlocal early
        stop, early = early, False
        await asyncio.sleep(0)
        turns = sum(m["role"] == "tool" for m in payload["messages"])
        return Response(mock_response() if stop or turns >= limits["depth"] else mock_response("step"))

    capture, replay = [TrackedBackend(limits["max_tool_output_bytes"], reverse) for _ in range(2)]
    api = Provider(cfg, limits, transport=respond)
    result = await asyncio.wait_for(Sampler(capture, meta, contract, api, path).run({}), 3)
    campaign = load_campaign(result["campaign"])
    assert campaign[0]["beam_schedule"] == "bounded-waves-v1"
    receipt = await asyncio.wait_for(Replay(replay, campaign, wait="zero").run({}), 3)
    assert result["status"] == receipt["status"] == "PASS"
    assert receipt["successful_rollouts"] == result["successes"]
    for backend in (capture, replay):
        assert not backend.live and not backend.snapshots
        assert backend.peak_vms <= limits["max_live_vms"]
        assert backend.peak_snapshots <= limits["max_snapshots"]
    assert result["peak_inflight_requests"] <= limits["max_inflight_requests"]
    return result, campaign, receipt, (capture, replay)


def test_out_of_order_scores_have_stable_ties_and_concurrent_tools(tmp_path):
    result, (meta, events), receipt, backends = asyncio.run(search(tmp_path, reverse=True))
    assert meta["budgets"]["max_tool_output_bytes"] == 32768
    assert result["peak_inflight_requests"] == 2
    assert all(b.peak_tools == 2 for b in backends)
    scores = [e for e in events if e["kind"] == "SCORE"]
    assert [s["branch_id"] for s in scores] == ["g0-r2", "g0-r1"]
    winner = next(e for e in events if e["kind"] == "SELECT")
    assert winner["payload"]["selected"] == ["g0-r1"]
    prune = next(e for e in events if e["kind"] == "PRUNE")
    assert set(prune["after"]) == {s["event_id"] for s in scores}
    for rows in (events, receipt["events"]):
        root_done = max(e["end_ns"] for e in rows if e["kind"] == "RETIRE" and
                        e["branch_id"] in {"g0-r1", "g0-r2"})
        assert min(e["start_ns"] for e in rows if e["kind"] == "FORK") >= root_done


def test_early_stop_is_part_of_wave_barrier(tmp_path):
    _, (_, events), _, _ = asyncio.run(search(tmp_path, early=True, fanout=3, max_tool_output_bytes=9000))
    retired = next(e for e in events if e["kind"] == "RETIRE" and e["branch_id"] == "g0-r1")
    scored = next(e for e in events if e["kind"] == "SCORE")
    third = next(e for e in events if e["kind"] == "START" and e["branch_id"] == "g0-r3")
    assert {retired["event_id"], scored["event_id"]} <= set(third["after"])


def test_narrow_parallel_beams_finish_within_both_budgets(tmp_path):
    result, (_, events), receipt, _ = asyncio.run(search(
        tmp_path, depth=3, width=2, fanout=4, max_live_vms=6, max_snapshots=8,
        groups=2, max_active_groups=2, max_inflight_requests=2))
    assert result["samples"] == result["successes"] == 16
    assert result["peak_live_vms"] == 6 and result["peak_inflight_requests"] == 2
    assert result["pruned"] == 16
    rows = {r["event_id"]: r for r in receipt["events"]}
    for e in events:
        assert all(rows[dep]["end_ns"] <= rows[e["event_id"]]["start_ns"] for dep in e["after"])
    assert receipt["timing"]["vm_queue_ns"] == sum(r["vm_queue_ns"] for r in rows.values()
                                                  if r["kind"] in ("START", "FORK"))


def test_legacy_trace_without_schedule_or_output_limit(tmp_path):
    _, (meta, events), _, _ = asyncio.run(search(tmp_path))
    with pytest.raises(ValueError, match="beam schedule"):
        TraceState(dict(meta, beam_schedule="unknown"))
    del meta["beam_schedule"], meta["complete_leaves"], meta["budgets"]["max_tool_output_bytes"]
    state = TraceState(meta)
    for event in events:
        state.consume(event)
    state.finish()
    replay = Replay(TrackedBackend(4096), (meta, events), wait="zero")
    assert asyncio.run(replay.run({}))["status"] == "PASS"
