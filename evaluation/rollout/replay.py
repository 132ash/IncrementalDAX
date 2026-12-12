"""Causal v2 replay. Only arrivals and model decisions are scheduled delays."""
import asyncio
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from graphlib import TopologicalSorter
import time
import uuid

from .events import check, feedback, identity, observation, semantic_evidence, wait_components
from .cache_control import decision_fields


class Clock:
    now = staticmethod(time.monotonic_ns)

    async def until(self, deadline):
        while (delta := deadline - self.now()) > 0:
            await asyncio.sleep(delta / 1e9)


def wait_ns(payload, mode):
    recorded = payload["observed_wait_ns"]
    if mode == "recorded":
        return recorded
    if mode == "zero":
        return 0
    if mode == "request-only":
        return wait_components(payload)["request_ns"]
    kind, _, value = mode.partition(":")
    try:
        scale = Decimal(value)
        check(kind in ("scaled", "fixed") and scale.is_finite() and scale >= 0, "invalid wait mode")
        return int((recorded if kind == "scaled" else 10**9) * scale)
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError("expected recorded, zero, request-only, scaled:N or fixed:seconds") from exc


def timing_plan(events, mode="recorded"):
    """Ideal lower bound, excluding physical work and admission contention."""
    finish, total = {}, 0
    for e in events:
        duration = wait_ns(e["payload"], mode) if e["kind"] == "MODEL_WAIT" else 0
        total += duration
        ready = max((finish[dep] for dep in e["after"]), default=0)
        if e["kind"] == "ARRIVE":
            ready = max(ready, e["payload"]["arrival_ns"])
        finish[e["event_id"]] = ready + duration
    return dict(wait_ns=total, critical_path_ns=max(finish.values(), default=0))


class Divergence(Exception):
    pass


class Replay:
    def __init__(self, backend, campaign, *, wait="recorded", monitor=None, verify=True,
                 clock=None, cache=False, run_id=None, control=None):
        self.backend, self.monitor = backend, monitor
        self.meta, self.events = campaign
        self.clock, self.wait, self.verify = clock or Clock(), wait, verify
        self.run_id = run_id or uuid.uuid4().hex
        self.vms, self.snapshots, self.rows, self.failures = {}, {}, {}, {}
        self.permits = asyncio.Semaphore(self.meta["budgets"]["max_live_vms"])
        self.control = control
        self.control_id = identity(control) if control is not None else None
        self.schedule = self.events
        if control is not None:
            check(cache, "frozen cache decisions require TVCache")
            graph, ordered = TopologicalSorter(), {}
            for event in self.events:
                eid = event["event_id"]
                decision = control.get(eid, {})
                sources = [decision[k] for k in ("hit_source", "restore_source") if k in decision]
                after = list(dict.fromkeys([*event["after"], *sources]))
                graph.add(eid, *after)
                ordered[eid] = dict(event, after=after)
            self.schedule = [ordered[eid] for eid in graph.static_order()]
        self.cache = None
        if cache:
            from .tvcache import ToolCache
            self.cache = ToolCache(self)
        self.tools = []
        self.birth = {}
        self.snapshot_birth = {}
        self.snapshot_life = []
        self.life = []
        self.terminal = {}
        self.cleanup_errors = []

    def elapsed(self):
        return self.clock.now() - self.origin

    async def allocate(self, key, snapshot=None):
        await self.permits.acquire()
        start = self.elapsed()
        try:
            self.vms[key] = (await self.backend.create(self.workload) if snapshot is None
                             else await self.backend.fork(snapshot))
            self.birth[key] = start
        except BaseException:
            self.permits.release()
            raise

    async def retire(self, key):
        if key in self.vms:
            await self.backend.delete(self.vms[key])
            del self.vms[key]
            self.permits.release()
            self.life.append(dict(group_id=key[0], branch_id=key[1], start_ns=self.birth.pop(key),
                                  end_ns=self.elapsed()))

    async def milestone(self, label, event):
        if self.monitor is not None:
            await self.monitor.milestone(label, group_id=event["group_id"], branch_id=event["branch_id"],
                                         generation=event["seq"])

    async def command(self, key, p):
        return await self.backend.exec(self.vms[key], dict(command=p["command"],
                                                           timeout=p.get("timeout", 180), persistent=True))

    async def action(self, e, row, key):
        p, kind = e["payload"], e["kind"]
        checkpoint = (key[0], p.get("checkpoint_id"))
        if kind == "ARRIVE":
            await self.clock.until(self.origin + p["arrival_ns"])
            row["arrival_lag_ns"] = self.elapsed() - p["arrival_ns"]
        elif kind == "START":
            if not self.cache:
                await self.allocate(key)
        elif kind == "MODEL_WAIT":
            requested = wait_ns(p, self.wait)
            start = self.clock.now()
            await self.clock.until(start + requested)
            actual = self.clock.now() - start
            row.update(requested_ns=requested, actual_ns=actual, wake_error_ns=actual-requested)
        elif kind == "TOOL":
            if self.cache:
                result = await self.cache.tool(key, e, row)
            else:
                result = await self.command(key, p)
            actual = observation(result)
            row.update(observed=actual, guest_ns=result.get("tool_wall_ns"))
            self.tools.append(dict(event_id=e["event_id"], cache_hit=row.get("cache_hit", False),
                                   result=dict(actual, tool_wall_ns=row["guest_ns"],
                                               guest_tool_cpu_s=result.get("guest_tool_cpu_s"))))
            mismatch = [k for k, value in p["expected"].items() if actual.get(k) != value]
            limit = self.meta["budgets"].get("max_tool_output_bytes", 4096)
            if "feedback_id" in p:
                row["feedback_id"] = identity(feedback(result, limit))
                if row["feedback_id"] != p["feedback_id"]:
                    mismatch.append("model feedback")
            row.update(strict_match=not mismatch, semantic_match=not mismatch)
            if mismatch:
                eligible = {"stdout_visible", "stderr_visible", "stdout_bytes", "stderr_bytes", "model feedback"}
                if (self.meta.get("feedback_policy") == "shell-v1" and "semantic_feedback_id" in p
                        and "model feedback" in mismatch and set(mismatch) <= eligible
                        and {"stdout_visible", "stderr_visible"}.intersection(mismatch)):
                    evidence = semantic_evidence(result, limit)
                    if evidence and all(p.get(k) == v for k, v in evidence.items()):
                        row.update(evidence, semantic_match=True)
                if not row["semantic_match"]:
                    raise Divergence("feedback differs: " + ", ".join(mismatch))
            if self.cache:
                self.cache.accept(key, row, result)
        elif kind == "TURN_END" and self.cache:
            await self.cache.commit(key, p, row)
        elif kind == "SNAPSHOT":
            if p["purpose"] != "rollout":
                row["omitted"] = p["purpose"]
            else:
                self.snapshots[checkpoint] = await self.backend.snapshot(self.vms[key])
                self.snapshot_birth[checkpoint] = self.elapsed()
                await self.milestone("after_setup_ckpt", e)
        elif kind == "FORK":
            await self.allocate(key, self.snapshots[checkpoint])
            await self.milestone("after_fork_ready", e)
        elif kind == "TERMINAL":
            self.terminal[key] = dict(group_id=key[0], branch_id=key[1], end_ns=self.elapsed(),
                                      terminal_reason=p["terminal_reason"], task_reward=None,
                                      sample=p.get("sample", True))
        elif kind in ("SCORE", "VERIFY") and "command" in p:
            if kind == "VERIFY" and not self.verify:
                row["verification"] = "deferred"
                return
            if self.cache:
                await self.cache.materialize(key, row)
            result = await self.command(key, p)
            if result.get("timed_out") or result["exit_code"] in (124, 126, 127):
                raise RuntimeError("verifier unavailable or timed out")
            score = int(result["exit_code"] == 0)
            field = "task_reward" if kind == "VERIFY" else "score"
            row[field] = score
            if kind == "VERIFY":
                self.terminal[key].update(task_reward=score)
            if score != p[field]:
                raise Divergence(field + " differs")
        elif kind == "RETIRE":
            if key in self.vms:
                await self.milestone("before_final_retire", e)
            await self.retire(key)
            if self.cache:
                self.cache.retire(key)
        elif kind == "RELEASE" and checkpoint in self.snapshots:
            await self.backend.delete_snapshot(self.snapshots[checkpoint])
            self.snapshot_life.append(dict(group_id=checkpoint[0], checkpoint_id=checkpoint[1],
                                           start_ns=self.snapshot_birth.pop(checkpoint), end_ns=self.elapsed()))
            del self.snapshots[checkpoint]
        elif kind in ("SCORE", "SELECT", "PRUNE"):
            row["decision"] = p

    async def consume(self, e, dependencies):
        if dependencies:
            await asyncio.gather(*dependencies)
        key = (e["group_id"], e["branch_id"])
        eid = e["event_id"]
        row = dict(run_id=self.run_id, event_id=eid, kind=e["kind"], group_id=key[0], branch_id=key[1],
                   turn_id=e["turn_id"], start_ns=self.elapsed(), status="PASS")
        self.rows[eid] = row
        # Failed branches still retire and release. A failed sibling need not poison its peers.
        blocked = next((dep for dep in e["after"] if self.rows[dep]["status"] != "PASS"), None)
        if blocked and e["kind"] not in ("RETIRE", "RELEASE"):
            self.failures.setdefault(key, blocked)
        try:
            if key in self.failures and e["kind"] not in ("RETIRE", "RELEASE"):
                row.update(status="BLOCKED", cause=self.failures[key])
            else:
                await self.action(e, row, key)
                if self.control is not None and eid in self.control:
                    if decision_fields(row) != self.control[eid]:
                        raise Divergence("controlled cache decision differs")
        except Exception as exc:
            self.failures.setdefault(key, eid)
            row.update(status="DIVERGED" if isinstance(exc, Divergence) else "ERROR", reason=str(exc))
        finally:
            row["end_ns"] = self.elapsed()
            row["elapsed_ns"] = row["end_ns"] - row["start_ns"]

    async def cleanup(self):
        for key in list(self.vms):
            try:
                await self.retire(key)
            except Exception as exc:
                self.cleanup_errors.append(str(exc))
        for handle in reversed(list(self.snapshots.values())):
            try:
                await self.backend.delete_snapshot(handle)
            except Exception as exc:
                self.cleanup_errors.append(str(exc))
        if self.cache:
            await self.cache.close()

    async def run(self, workload, plan=None):
        self.workload = workload
        self.origin = self.clock.now()
        tasks = {}
        try:
            for event in self.schedule:
                deps = [tasks[dep] for dep in event["after"]]
                tasks[event["event_id"]] = asyncio.create_task(self.consume(event, deps))
            # Fail closed if a malformed scheduling constraint stalls admission.
            async with asyncio.timeout(self.meta["budgets"].get("wall_seconds", 14400)):
                await asyncio.gather(*tasks.values())
        finally:
            for task in tasks.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            await self.cleanup()
        elapsed = self.elapsed()
        rows = [self.rows[e["event_id"]] for e in self.events]
        totals = defaultdict(int)
        for row in rows:
            totals[row["kind"]] += row["elapsed_ns"]
        first = min((r for r in rows if r["status"] in ("DIVERGED", "ERROR")),
                    key=lambda r: r["end_ns"], default=None)
        errors = any(r["status"] == "ERROR" for r in rows) or self.cleanup_errors
        equivalent = not self.failures and not self.cleanup_errors
        normalized = [r["event_id"] for r in rows if r.get("normalized_fields")]
        completed = [r for key, r in self.terminal.items() if key not in self.failures and r["sample"]]
        arrivals = defaultdict(list)
        for row in rows:
            if row["kind"] == "ARRIVE":
                arrivals[row["group_id"]].append(row["end_ns"])
        groups = {}
        for gid, times in arrivals.items():
            terminals = [r for r in self.terminal.values() if r["group_id"] == gid]
            end = max((r["end_ns"] for r in terminals), default=None)
            groups[gid] = dict(first_arrival_ns=min(times), last_terminal_ns=end,
                               duration_ns=end - min(times) if end is not None else None,
                               completed=sum(r["group_id"] == gid for r in completed))
        logical = {}
        for r in rows:
            key = (r["group_id"], r["branch_id"])
            if r["status"] == "PASS" and r["kind"] in ("START", "FORK"):
                logical[key] = dict(group_id=key[0], branch_id=key[1], start_ns=r["start_ns"])
            elif r["kind"] == "RETIRE" and key in logical:
                logical[key]["end_ns"] = r["end_ns"]
        return dict(status="PASS" if equivalent else "FAIL", mode=self.meta["strategy"], trace_version=2,
                    run_id=self.run_id, events_sha256=self.meta["events_sha256"], elapsed_ns=elapsed,
                    infra_status="error" if errors else "ok", replay_equivalent=equivalent,
                    strict_equivalent=equivalent and not normalized, normalized_event_ids=normalized,
                    feedback_policy=self.meta.get("feedback_policy", "strict"),
                    first_difference=first, events=rows, tools=self.tools, vm_lifetimes=self.life,
                    terminal=list(self.terminal.values()), completed_rollouts=len(completed),
                    groups=groups, snapshot_lifetimes=self.snapshot_life,
                    logical_lifetimes=list(logical.values()), cache_control_id=self.control_id,
                    mean_live_vms=sum(r["end_ns"]-r["start_ns"] for r in self.life)/max(1,elapsed),
                    expected_rollouts=sum(e["kind"] == "TERMINAL" and e["payload"].get("sample", True)
                                          for e in self.events),
                    verified_rollouts=sum(r["task_reward"] is not None for r in completed),
                    successful_rollouts=sum(r["task_reward"] == 1 for r in completed),
                    last_terminal_ns=max((r["end_ns"] for r in self.terminal.values()), default=None),
                    cleanup_errors=self.cleanup_errors, cache=self.cache.stats if self.cache else None,
                    timing=dict(tool_wall_ns=totals["TOOL"], by_kind_ns=dict(totals),
                                lifecycle_ns=sum(totals[k] for k in ("START", "FORK", "SNAPSHOT", "RETIRE", "RELEASE")),
                                monitor_pause_ns=self.monitor.monitor_pause_ns if self.monitor else 0,
                                wait_requested_ns=sum(r.get("requested_ns", 0) for r in rows),
                                wait_actual_ns=sum(r.get("actual_ns", 0) for r in rows)))
