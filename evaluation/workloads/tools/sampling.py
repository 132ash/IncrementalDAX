"""Causal sample collection. A committed turn is the only snapshot boundary."""
from __future__ import annotations

import asyncio
from collections import deque
import copy
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import math
import os
import random
from pathlib import Path
import time

from deepseek_client import assert_no_secrets
from model_client import initial_messages, tool_result
from evaluation.rollout.diagnostics import exception_details, verifier_summary
from evaluation.rollout.events import Recorder, canonical, feedback, feedback_bytes, identity, observation
from evaluation.rollout.history import choose_reference, reusable_turns
from evaluation.rollout.vm.transport import ShellExited

DEFAULTS = dict(group_size=1, groups=1, max_active_groups=1, max_live_vms=4, max_snapshots=16,
                max_inflight_requests=4, max_turns=None, max_tools=None, max_total_tokens=None,
                max_cost_usd=None, wall_seconds=None, step_timeout_sec=180, max_tool_output_bytes=32768,
                width=2, fanout=2, depth=3, branch_points=2, simulations=8, seed=0)
PROVIDER_ERRORS = {"provider_protocol_error", "provider_failure", "provider_halted",
                   "usage_exceeded_reservation", "indeterminate"}


def budgets(strategy, overrides=None):
    limits = DEFAULTS | (overrides or {})
    if limits.keys() != DEFAULTS.keys():
        raise ValueError("unknown budget field")
    for name, value in limits.items():
        if value is None and DEFAULTS[name] is None:
            continue
        if name == "max_cost_usd":
            if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                raise ValueError("invalid cost ceiling")
        elif type(value) is not int or value < (0 if name in {"seed", "max_snapshots"} else 1):
            raise ValueError("invalid " + name)
    if strategy == "beam-search" and limits["max_live_vms"] < (
            (limits["width"] + 1) * min(limits["groups"], limits["max_active_groups"])):
        raise ValueError("online beam ranking needs room for each active beam and one candidate per group")
    needed = {"cold-grpo": 0, "setup-prefix": 1, "bpo": 1, "branch-uniform": limits["branch_points"],
              "beam-search": 2 * limits["width"], "mcts": limits["simulations"]}[strategy]
    if limits["max_snapshots"] < needed * min(limits["groups"], limits["max_active_groups"]):
        raise ValueError("insufficient concurrent snapshot budget for requested search")
    return limits


@dataclass
class State:
    name: str
    messages: list
    turn: int = 0
    tools: int = 0
    history: str = ""
    commands: list = field(default_factory=list)
    done: str | None = None


@dataclass
class Saved:
    checkpoint: str
    state: State
    handle: object


@dataclass
class Node:
    branch: str = "root"
    saved: Saved | None = None
    visits: int = 0
    total: int = 0
    children: list = field(default_factory=list)

    def stats(self):
        return dict(branch=self.branch, visits=self.visits, value=self.total)

    def expandable(self, fanout):
        if self.branch != "root" and self.saved is None:
            return False
        return len(self.children) < fanout or any(c.expandable(fanout) for c in self.children)


class Sampler:
    def __init__(self, backend, metadata, contract, provider, directory, *, resume=None, pause_after=None):
        self.backend, self.meta, self.contract = backend, metadata, contract
        self.api, self.directory = provider, Path(directory)
        self.limits = metadata["budgets"]
        self.slots = asyncio.Semaphore(self.limits["max_live_vms"])
        active = min(self.limits["groups"], self.limits["max_active_groups"])
        self.stop_after = pause_after if pause_after is not None else self.limits["groups"]
        state = resume or {}
        self.trace = state["trace"] if resume else Recorder(metadata)
        self.next_group = state.get("completed", 0)
        if not self.next_group < self.stop_after <= self.limits["groups"]:
            raise ValueError("pause must include at least one new group")
        self.lanes = state.get("lanes", [[] for _ in range(active)])
        self.segments = state.get("segments", [])
        self.elapsed_ns = state.get("elapsed_ns", 0)
        self.journal_position = state.get("journal_size", 0)
        if resume:
            self.api.tokens, self.api.cost = state["tokens"], state["cost"]
            self.api.fingerprint, self.api.peak = state["fingerprint"], state["api_peak"]
        self.live, self.snapshots = {}, {}
        self.peak = state.get("peak", 0)
        self.outcomes = state.get("outcomes", [])
        self.setup_missing = state.get("setup_missing", [])
        self.journal = None
        self.requests_pending = set()
        self.requests_drained = asyncio.Event()
        self.requests_drained.set()
        self.interrupted = []

    def failure_diagnostics(self):
        return dict(committed_turns=sum(e["kind"] == "TURN_END" for e in self.trace.events),
                    recorded_events=len(self.trace.events), interrupted=self.interrupted,
                    provider_indeterminate=self.api.indeterminate,
                    decisions_awaiting_return=len(self.requests_pending))

    def mark(self, operation, state, **info):
        self.journal.write(canonical(dict(operation=operation, branch=state.name,
                                          time_ns=self.trace.now(), **info)) + b"\n")
        self.journal.flush()

    def check_running(self):
        if self.api.halted:
            # Another lane is waiting for outstanding provider receipts. Stop
            # this branch without causing TaskGroup to cancel those requests.
            raise asyncio.CancelledError

    @asynccontextmanager
    async def pending(self, operation, state, **info):
        self.check_running()
        started = self.trace.now()
        self.mark(operation + "_intent", state, **info)
        if operation == "request":
            self.requests_pending.add(info["request_id"])
            self.requests_drained.clear()
        try:
            yield
        except BaseException as exc:
            # A cancelled call may still be running in the service or HTTP worker.
            info.pop("command", None)
            details = dict(elapsed_ns=self.trace.now() - started, **exception_details(exc))
            if operation == "request" and hasattr(exc, "attempt_number"):
                details.update(attempt_number=exc.attempt_number, request_budget=exc.request_budget)
            self.interrupted.append(dict(operation=operation, branch=state.name, turn=state.turn,
                                         open_decisions=len(self.requests_pending),
                                         active_requests=self.api.active, **details))
            if isinstance(exc, ShellExited):
                info["error"] = str(exc)
            self.mark(operation + "_indeterminate", state, **info, **details)
            if isinstance(exc, ShellExited) and operation != "request":
                # Stop new work and retries before TaskGroup cancels siblings.
                # In-flight calls retain their individual transport timeouts.
                self.api.halted = True
                await self.requests_drained.wait()
            raise
        finally:
            if operation == "request":
                self.requests_pending.remove(info["request_id"])
                if not self.requests_pending:
                    self.requests_drained.set()

    async def cleanup(self):
        errors = []
        for remove, handles in (
            (self.backend.delete, list(self.live.values())),
            (self.backend.delete_snapshot, [s.handle for s in reversed(list(self.snapshots.values()))]),
        ):
            for handle in handles:
                try:
                    await remove(handle)
                except Exception as error:
                    errors.append(error)
        if errors:
            raise ExceptionGroup("sampling cleanup failed", errors)

    async def run_lane(self, lane):
        while self.next_group < self.stop_after:
            self.check_running()
            group = Group(self, self.next_group, self.lanes[lane])
            self.next_group += 1
            await group.run()
            self.lanes[lane] = [s.last for (gid, _), s in self.trace.state.branches.items() if gid == group.group]
            if (self.directory / "PAUSE").exists():
                # Stop admitting groups. Existing groups finish without cancellation.
                self.stop_after = self.next_group

    async def run(self, workload, plan=None):
        self.workload = workload
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = "ab" if self.journal_position else "xb"
        with (self.directory / "journal.jsonl").open(mode) as self.journal:
            if self.journal.tell() != self.journal_position:
                raise ValueError("journal changed before restart")
            self.trace.origin = time.monotonic_ns() - self.elapsed_ns
            segment = dict(first_seq=len(self.trace.events), start_ns=self.elapsed_ns)
            self.segments.append(segment)
            self.journal.write(canonical(dict(operation="clock_segment", **segment)) + b"\n")
            self.journal.flush()
            if self.journal_position:
                # Make the previous pause unconsumable before any new paid work.
                os.fsync(self.journal.fileno())
            try:
                wall = self.limits["wall_seconds"]
                async with asyncio.timeout(None if wall is None else wall - self.elapsed_ns / 10**9):
                    async with asyncio.TaskGroup() as tasks:
                        for lane in range(len(self.lanes)):
                            tasks.create_task(self.run_lane(lane))
            finally:
                await self.cleanup()
            self.journal_position = self.journal.tell()
        elapsed = self.trace.now()
        paused = self.next_group < self.limits["groups"]
        self.trace.metadata["clock_segments"] = self.segments
        campaign = None if paused else str(self.trace.seal(self.directory / "frozen"))
        results = [r for r in self.outcomes if r["group"] not in self.setup_missing]
        group_rewards = {}
        group_paths = {}
        for result in results:
            group_rewards.setdefault(result["group"], []).append(result["task_reward"])
            group_paths.setdefault(result["group"], set()).add(result["path_id"])
        requests = [e["payload"] for e in self.trace.events if e["kind"] == "MODEL_WAIT"]
        usage = [p["usage"] for p in requests if p["usage"] is not None]
        unknown_usage = sum(bool(a.get("usage_unknown")) for p in requests for a in p["attempts"])
        starts = {e["branch_id"]: e["end_ns"] for e in self.trace.events if e["kind"] in ("START", "FORK")}
        held = sum(e["end_ns"] - starts[e["branch_id"]] for e in self.trace.events if e["kind"] == "RETIRE")
        status = "FAIL" if any(r["infra_status"] != "ok" for r in self.outcomes) else "PAUSED" if paused else "PASS"
        return dict(status=status, completed_groups=self.next_group, segment_elapsed_ns=elapsed - self.elapsed_ns,
                    elapsed_ns=elapsed, campaign=campaign, terminals=self.outcomes, samples=len(results),
                    group_rewards=group_rewards, mean_live_vms=held / max(1, elapsed),
                    duplicate_fraction_by_group={g: 1 - len(group_paths[g]) / len(r) for g, r in group_rewards.items()},
                    zero_variance_groups=[g for g, values in group_rewards.items()
                                          if len(values) > 1 and None not in values and len(set(values)) == 1],
                    pruned=sum(e["kind"] == "PRUNE" for e in self.trace.events),
                    unverified=sum(r["task_reward"] is None for r in results),
                    distinct_paths=len({r["path_id"] for r in results}),
                    successes=sum(r["task_reward"] == 1 for r in results),
                    verified_failures=sum(r["task_reward"] == 0 for r in results),
                    infra_failures=sum(r["infra_status"] != "ok" for r in self.outcomes),
                    requests=sum(len(p["attempts"]) for p in requests),
                    reported_tokens=sum(u["prompt_tokens"] + u["completion_tokens"] for u in usage),
                    requests_with_usage=len(usage),
                    mean_inflight_requests=sum(a["end_ns"] - a["start_ns"] for p in requests
                                               for a in p["attempts"]) / max(1, elapsed),
                    peak_live_vms=self.peak, peak_inflight_requests=self.api.peak,
                    setup_not_covered=self.setup_missing,
                    unknown_usage_attempts=unknown_usage,
                    estimated_cost_usd=None if self.api.indeterminate or unknown_usage else self.api.cost)


class Group:
    def __init__(self, sampler, index, previous_group):
        self.previous_group = previous_group
        self.s, self.group = sampler, f"g{index}"
        self.e = sampler.contract["manifest"]["execution"]
        self.rng = random.Random(sampler.limits["seed"] + index)
        self.limits = sampler.limits
        self.now = sampler.trace.now
        self.serial = 0

    def emit(self, kind, state, payload, **kw):
        return self.s.trace.emit(kind, state.name, payload, group_id=self.group, **kw)["event_id"]

    async def begin(self, saved=None, *, after=(), reference=None, opening=()):
        self.serial += 1
        name = f"{self.group}-r{self.serial}"
        if saved:
            state = copy.deepcopy(saved.state)
            state.name = name
        else:
            inputs = [*self.e.get("static_inputs", []), *self.e["uploads"]]
            state = State(name, initial_messages(self.s.contract["prompt"], inputs,
                                                 repo_guidance=self.s.meta.get("repo_guidance", False),
                                                 guide=self.s.meta.get("guide"), opening=opening))
            arrival = dict(arrival_ns=0 if self.previous_group or after else self.now())
            if reference is not None:
                # Capture timestamps stay real. Predecessors are prompt sources,
                # never replay dependencies or time offsets.
                arrival.update(arrival_ns=0, reference=reference, system_id=identity(state.messages[0]["content"]))
                self.s.mark("opening_selected", state, **arrival)
            self.emit("ARRIVE", state, arrival, after=[*self.previous_group, *after])
        queued = self.now()
        await self.s.slots.acquire()
        start = self.now()
        operation = "fork" if saved else "start"
        async with self.s.pending(operation, state):
            if saved:
                sid = await self.s.backend.fork(saved.handle)
                payload = dict(checkpoint_id=saved.checkpoint, parent_branch_id=saved.state.name,
                               parent_turn_id=saved.state.turn, history_id=saved.state.history)
            else:
                sid = await self.s.backend.create(self.s.workload)
                payload = {}
        self.s.live[name] = sid
        self.s.mark(operation + "_returned", state)
        self.s.peak = max(self.s.peak, len(self.s.live))
        self.emit("FORK" if saved else "START", state, dict(payload, queue_ns=start - queued),
                  after=after, start_ns=start)
        return state

    async def retire(self, state):
        start = self.now()
        await self.s.backend.delete(self.s.live[state.name])
        del self.s.live[state.name]
        self.s.slots.release()
        return self.emit("RETIRE", state, {}, start_ns=start)

    async def capture(self, state, trigger):
        checkpoint = f"{state.name}-{state.turn}"
        async with self.s.pending("snapshot", state, checkpoint_id=checkpoint):
            start = self.now()
            handle = await self.s.backend.snapshot(self.s.live[state.name])
        saved = Saved(checkpoint, copy.deepcopy(state), handle)
        self.s.snapshots[checkpoint] = saved
        self.emit("SNAPSHOT", state, dict(checkpoint_id=checkpoint, purpose="rollout",
                  history_id=state.history, trigger=trigger), turn_id=state.turn, start_ns=start)
        self.s.mark("snapshot_committed", state, checkpoint_id=checkpoint)
        return saved

    async def release(self, saved, *, after=()):
        start = self.now()
        await self.s.backend.delete_snapshot(saved.handle)
        del self.s.snapshots[saved.checkpoint]
        return self.emit("RELEASE", saved.state, dict(checkpoint_id=saved.checkpoint), after=after, start_ns=start)

    async def execute(self, state, command, timeout, *, call_id=None, purpose="tool"):
        intent = dict(turn=state.turn, command_id=identity(command), timeout=timeout, purpose=purpose)
        if call_id is not None:
            # Keep exact model tools in the private journal even if the turn
            # never commits. Scorers and verifiers only need their digest.
            assert_no_secrets(command)
            intent.update(call_id=call_id, command=command)
        step = dict(command=command, timeout=timeout, persistent=True)
        if purpose == "tool":
            step["output_limit"] = self.limits["max_tool_output_bytes"]
        async with self.s.pending("tool", state, **intent):
            result = await self.s.backend.exec(self.s.live[state.name], step)
        observed = observation(result)
        evidence = {}
        if result.get("shell_diagnostics"):
            evidence["shell_diagnostics"] = result["shell_diagnostics"]
        if purpose == "verify" and (result.get("timed_out") or result["exit_code"]):
            # Private journal only. The model never sees this terminal output.
            bounded = feedback(result, min(4096, self.limits["max_tool_output_bytes"]))
            try:
                assert_no_secrets(bounded)
            except ValueError:
                evidence["verifier_feedback_withheld"] = True
            else:
                evidence["verifier_feedback"] = bounded
        self.s.mark("tool_returned", state, turn=state.turn, purpose=purpose, result=observed, **evidence)
        return result, observed

    async def turn(self, state):
        state.turn += 1
        rid = f"{state.name}-{state.turn}"
        async with self.s.pending("request", state, request_id=rid, turn=state.turn):
            reply = await self.s.api.decide(state.messages, rid, self.now)
        p = reply.metadata
        self.s.mark("request_returned", state, request=p)
        self.s.check_running()
        self.emit("MODEL_WAIT", state, p, turn_id=state.turn, start_ns=p["ready_ns"], end_ns=p["decision_ns"])
        state.messages.extend(reply.items)
        returned = []
        for cid, command in reply.calls:
            if state.tools == self.limits["max_tools"]:
                state.done = "tool_limit"
                break
            started = self.now()
            timeout = self.limits["step_timeout_sec"]
            result, observed = await self.execute(state, command, timeout, call_id=cid)
            content = feedback(result, self.limits["max_tool_output_bytes"])
            assert_no_secrets(content)
            # Keep only the bounded, model-visible tool feedback in the private
            # campaign journal. The frozen trace contains no raw conversations.
            self.s.mark("feedback_ready", state, turn=state.turn, call_id=cid, feedback=content)
            state.messages.append(tool_result(self.s.api.cfg["provider"], cid, content))
            payload = dict(call_id=cid, command=command, expected=observed,
                           timeout=timeout, feedback_id=identity(content))
            if len(feedback_bytes(result)) > self.limits["max_tool_output_bytes"]:
                payload["feedback_truncated"] = True
            self.emit("TOOL", state, payload, turn_id=state.turn, start_ns=started)
            state.commands.append((state.turn, command))
            returned.append(cid)
            state.tools += 1
            if result.get("timed_out"):
                state.done = "tool_timeout"
                break
        if not reply.calls:
            state.done = p["finish_reason"]
        elif state.done is None:
            if state.tools == self.limits["max_tools"]:
                state.done = "tool_limit"
            elif state.turn == self.limits["max_turns"]:
                state.done = "turn_limit"
        state.history = identity(state.messages)
        tools, turns = self.limits["max_tools"], self.limits["max_turns"]
        self.emit("TURN_END", state, dict(call_ids=returned, history_id=state.history,
                  truncated=returned != p["call_ids"], continuable=state.done is None,
                  remaining_tools=None if tools is None else tools - state.tools,
                  remaining_turns=None if turns is None else turns - state.turn), turn_id=state.turn)
        self.s.mark("turn_committed", state, history_id=state.history, turn=state.turn)

    async def score(self, state, probe):
        # Keep one binary event per command. Replay checks *which* probes
        # succeeded, even when different pass/fail patterns have the same sum.
        checks = self.s.meta.get("stage_checks") if probe == "stage_probe" else None
        if not checks:
            checks = [dict(command="(\n" + self.e[probe] + "\n)")]
        passed = 0
        for index, check in enumerate(checks, 1):
            started = self.now()
            command = check["command"]
            result, _ = await self.execute(state, command, 60, purpose=probe)
            if result.get("timed_out") or result["exit_code"] in (124, 126, 127):
                raise RuntimeError("stage scorer unavailable")
            score = int(result["exit_code"] == 0)
            passed += score
            payload = dict(command=command, timeout=60, score=score, source=probe)
            if "id" in check:
                payload["check_id"] = check["id"]
                if index == len(checks):
                    payload.update(passed=passed, total=len(checks))
            event = self.emit("SCORE", state, payload, start_ns=started)
        return passed, event

    async def finish(self, state):
        reason = state.done
        self.emit("TERMINAL", state, dict(terminal_reason=reason, sample=self.group not in self.s.setup_missing))
        reward = None
        error = reason in PROVIDER_ERRORS or reason == "tool_timeout"
        # A local admission limit stops model calls. The VM is still healthy,
        # so judge its actual state, including an untouched checkout.
        if not error:
            rule = self.s.contract["verify"]
            started = self.now()
            result, _ = await self.execute(state, rule["command"], rule["timeout"], purpose="verify")
            error = result.get("timed_out") or result["exit_code"] in (124, 126, 127)
            reward = None if error else int(result["exit_code"] == 0)
            self.emit("VERIFY", state, dict(rule, task_reward=reward, verifier=verifier_summary(result)),
                      start_ns=started)
        self.s.outcomes.append(dict(group=self.group, branch=state.name, terminal_reason=reason,
                                    infra_status="error" if error else "ok", task_reward=reward,
                                    path_id=identity(state.commands)))
        await self.retire(state)
        return reward

    async def rollout(self, saved=None, *, after=()):
        state = await self.begin(saved, after=after)
        if saved and self.s.meta["strategy"] == "setup-prefix":
            if not (await self.score(state, "setup_probe"))[0]:
                raise RuntimeError("setup artifact differs after restore")
        while not state.done:
            await self.turn(state)
        await self.finish(state)

    async def fanout(self, jobs):
        async with asyncio.TaskGroup() as tasks:
            for saved, after in jobs:
                tasks.create_task(self.rollout(saved, after=after))
        # TaskGroup treats cancelled children as normal completion. Their VMs
        # still depend on the snapshots until the sampler's ordered cleanup.
        self.s.check_running()

    async def history_group(self):
        paths, previous = {}, []
        selection = self.s.meta["guide"]["selection"]
        async def independent(ref, opening):
            state = await self.begin(reference=ref, opening=opening)
            while not state.done:
                await self.turn(state)
            await self.finish(state)

        for _ in range(self.limits["group_size"]):
            reference, opening = choose_reference(paths, previous, selection)
            state = await self.begin(reference=reference, opening=opening)
            start = len(self.s.trace.events)
            while not state.done:
                await self.turn(state)
            end = len(self.s.trace.events)
            await self.finish(state)
            previous.append(reference)
            if self.s.api.indeterminate:
                break
            if state.done == "stop":
                paths[state.name] = reusable_turns(self.s.trace.events[start:end], selection)
            if self.s.meta["guide"].get("schedule") == "first-then-three":
                # Compute all openings before any of these peers can make a tool call.
                async with asyncio.TaskGroup() as group:
                    for _ in range(3):
                        ref, opening = choose_reference(paths, previous, selection)
                        previous.append(ref)
                        group.create_task(independent(ref, opening))
                self.s.check_running()
                return

    async def setup(self):
        state = await self.begin()
        initial, _ = await self.score(state, "setup_probe")
        while not state.done:
            await self.turn(state)
            if not initial and not state.done and (await self.score(state, "setup_probe"))[0]:
                saved = await self.capture(state, "first_complete_setup")
                retired = await self.retire(state)
                await self.fanout([(saved, [retired])] * self.limits["group_size"])
                await self.release(saved)
                return
        self.s.setup_missing.append(self.group)
        await self.finish(state)

    async def bpo(self):
        """Sample the backbone once, then continue from a predeclared decision boundary."""
        trunk = await self.begin()
        saved = None
        while not trunk.done:
            await self.turn(trunk)
            if not trunk.done and trunk.turn == self.s.meta["branch_turn"]:
                saved = await self.capture(trunk, "decision_boundary")
        await self.finish(trunk)
        # An early answer is still a real trace. Coverage checks reject a missing cut.
        if saved is None:
            return
        selected = self.emit("SELECT", trunk, dict(rule="decision_boundary", checkpoints=[saved.checkpoint]))
        await self.fanout([(saved, [selected])] * (self.limits["group_size"] - 1))
        await self.release(saved)

    async def uniform(self):
        trunk = await self.begin()
        reservoir = []
        seen = 0
        while not trunk.done:
            await self.turn(trunk)
            if trunk.done:
                break
            seen += 1
            slot = seen - 1 if seen <= self.limits["branch_points"] else self.rng.randrange(seen)
            keep = slot < self.limits["branch_points"]
            self.emit("SELECT", trunk, dict(rule="reservoir", seen=seen, slot=slot, selected=keep))
            if keep:
                if slot < len(reservoir):
                    await self.release(reservoir[slot])
                    reservoir[slot] = await self.capture(trunk, "reservoir_replacement")
                else:
                    reservoir.append(await self.capture(trunk, "reservoir"))
        await self.finish(trunk)
        selected = self.emit("SELECT", trunk, dict(rule="uniform", checkpoints=[s.checkpoint for s in reservoir]))
        await self.fanout([(s, [selected]) for s in reservoir for _ in range(self.limits["fanout"] - 1)])
        for saved in reservoir:
            await self.release(saved)

    async def finish_leaf(self, state):
        """Continue a search leaf in place, without creating another search node."""
        if not self.s.meta.get("complete_leaves", True):
            state.done = state.done or "depth_limit"
        while not state.done:
            await self.turn(state)
        return await self.finish(state)

    async def beam_candidate(self, parent, after, last_level):
        state = await self.begin(parent, after=after)
        await self.turn(state)
        if state.done or last_level:
            await self.finish_leaf(state)
            return state, None
        score, _ = await self.score(state, "stage_probe")
        return state, score

    async def beam(self):
        # A winner holds a VM until the level is ranked. Reserve each active
        # group enough room to score another candidate without waiting on a peer.
        capacity = self.limits["max_live_vms"] // len(self.s.lanes)
        width = self.limits["width"]
        numeric_ties = bool(self.s.meta.get("stage_checks"))
        if capacity <= width:
            raise ValueError("beam needs room for one more candidate per group")
        candidates = [None]
        after = []
        for level in range(self.limits["depth"]):
            ranking = []
            pending = deque(p for p in candidates for _ in range(self.limits["fanout"]))
            last_level = level + 1 == self.limits["depth"]
            while pending:
                count = min(len(pending), capacity - len(ranking))
                async with asyncio.TaskGroup() as tasks:
                    jobs = [tasks.create_task(self.beam_candidate(pending.popleft(), after, last_level))
                            for _ in range(count)]
                self.s.check_running()
                # Freeze the wave barrier, including early terminals. Replay
                # must wait for the same scores and released VM slots.
                after = [self.s.trace.state.branches[self.group, name].last for _, name, _ in ranking]
                for job in jobs:
                    state, score = job.result()
                    after.append(self.s.trace.state.branches[self.group, state.name].last)
                    if score is not None:
                        ranking.append((-score, state.name, state))
                # Branch IDs are deliberately unpadded. Numeric ties retain r9 before r10.
                if numeric_ties:
                    ranking.sort(key=lambda row: (row[0], int(row[1].rsplit("-r", 1)[1])))
                else:
                    ranking.sort()
                while len(ranking) > width:
                    _, _, drop = ranking.pop()
                    self.emit("PRUNE", drop, dict(rule="top-b", depth=level + 1), after=after)
                    after = [await self.retire(drop)]
            if ranking:
                tie_break = "branch_number" if numeric_ties else "branch_id"
                after = [self.emit("SELECT", ranking[0][2], dict(rule="top-b", tie_break=tie_break,
                         selected=[n for _, n, _ in ranking]), after=after)]
            # Keep the same snapshot, retirement and release order on replay.
            kept = []
            for _, _, state in ranking:
                self.emit("SELECT", state, dict(rule="retain", depth=level + 1), after=after)
                kept.append(await self.capture(state, "top-b"))
                after = [await self.retire(state)]
            for parent in candidates:
                if parent:
                    after = [await self.release(parent, after=after)]
            if not kept:
                return
            candidates = kept

    async def mcts(self):
        root = Node()
        after = []
        for _ in range(self.limits["simulations"]):
            path, node = [root], root
            if not root.expandable(self.limits["fanout"]):
                break
            while len(node.children) >= self.limits["fanout"]:
                choices = [child for child in node.children if child.expandable(self.limits["fanout"])]
                def uct(child):
                    return child.total / child.visits + math.sqrt(2 * math.log(node.visits) / child.visits)
                node = max(choices, key=uct)
                path.append(node)
            stats = [n.stats() | dict(children=[c.stats() for c in n.children]) for n in path]
            decision = dict(rule="uct", before=stats, exploration=math.sqrt(2), parent=node.branch)
            if node.saved:
                after = [self.emit("SELECT", node.saved.state, decision, after=after)]
            state = await self.begin(node.saved, after=after)
            await self.turn(state)
            if not node.saved:
                self.emit("SELECT", state, decision)
            child = Node(branch=state.name)
            node.children.append(child)
            path.append(child)
            if state.done or state.turn == self.limits["depth"]:
                value = await self.finish_leaf(state)
                if value is None:
                    after = [self.s.trace.state.branches[self.group, state.name].last]
                    break
            else:
                value, _ = await self.score(state, "stage_probe")
                child.saved = await self.capture(state, "uct")
                await self.retire(state)
            for vertex in path:
                vertex.visits += 1
                vertex.total += value
            after = [self.emit("SCORE", state, dict(score=value, source="backpropagation",
                               after=[n.stats() for n in path]))]
        # Even unexpanded siblings stay available through the final simulation.
        for saved in reversed(list(self.s.snapshots.values())):
            if saved.state.name.startswith(self.group + "-"):
                after = [await self.release(saved, after=after)]

    async def run(self):
        strategy = self.s.meta["strategy"]
        if strategy == "cold-grpo" and self.s.meta.get("guide", {}).get("mode") == "history":
            await self.history_group()
        elif strategy == "cold-grpo":
            await self.fanout([(None, [])] * self.limits["group_size"])
        elif strategy == "setup-prefix":
            await self.setup()
        elif strategy == "bpo":
            await self.bpo()
        elif strategy == "branch-uniform":
            await self.uniform()
        elif strategy == "beam-search":
            await self.beam()
        elif strategy == "mcts":
            await self.mcts()
        else:
            raise ValueError("unknown sampling strategy")
