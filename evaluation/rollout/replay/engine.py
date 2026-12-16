"""Causal v2 replay. Only arrivals and model decisions are scheduled delays."""
import asyncio
from collections import defaultdict
from decimal import Decimal, InvalidOperation
import time
import uuid

from ..diagnostics import exception_details, feedback_change, verifier_summary
from ..events import check, execution_matches, feedback, identity, observation, semantic_evidence, wait_components
from ..vm.damon import GuestChecks, sample_guest
from ..vm.dax_evidence import record_dax
from .cache_control import controlled_schedule, decision_fields
from .errors import Divergence
from .parent import check_restore_graph, physical_events, restore_schedule
from .tvcache import ToolCache


class Clock:
    now = staticmethod(time.monotonic_ns)

    async def until(self, deadline):
        while (delta := deadline - self.now()) > 0:
            await asyncio.sleep(delta / 1e9)


def wait_ns(payload, mode):
    recorded = payload.get("imported_wait_ns", payload["observed_wait_ns"])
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


def timing_plan(events, mode="recorded", *, gate_ns=0, arrival_offset_ns=0):
    """Ideal lower bound, excluding physical work and admission contention."""
    finish, total = {}, 0
    for e in events:
        duration = wait_ns(e["payload"], mode) if e["kind"] == "MODEL_WAIT" else 0
        total += duration
        ready = max((finish[dep] for dep in e["after"]), default=gate_ns)
        if e["kind"] == "ARRIVE":
            ready = max(ready, arrival_offset_ns + e["payload"]["arrival_ns"])
        finish[e["event_id"]] = ready + duration
    return dict(wait_ns=total, critical_path_ns=max(finish.values(), default=0))


def tool_check(meta, cache=False):
    """Only explicit output fixtures and shared cache entries assert tool text."""
    return "output" if cache or (meta["source"] == "fixture" and "input_trace_sha256" not in meta) else "execution"


def check_replay_input(meta):
    """Archived HF graphs may be audited but their injected commands must never run."""
    check(meta.get("network") != "hf-mirror" and ("hf_input" not in meta or (
        meta.get("network", "offline") == "offline"
        and meta["hf_input"] == {"input": "image", "protocol": "frozen"}
        and meta.get("events_sha256") and meta["events_sha256"] == meta.get("source_events_sha256"))),
        "HF replay requires the frozen offline image trace")


class Replay:
    def __init__(self, backend, campaign, *, wait="recorded", monitor=None, verify=True,
                 clock=None, cache=False, run_id=None, control=None, original_feedback=None,
                 checkpoint_pause_ns=0, measure_rewards=False, parent_policy="resume"):
        self.backend, self.monitor = backend, monitor
        self.ablation = getattr(backend, "ablation", False) is True
        self.guest_checks = None
        check(not measure_rewards or (self.ablation and verify), "measuring rewards requires verified ablation")
        self.measure_rewards = measure_rewards
        self.awaiting_first_tool = set()
        self.meta, self.events = campaign
        check_replay_input(self.meta)
        check(not any("hf_action" in e["payload"] for e in self.events), "archived HF tool")
        check(parent_policy in ("resume", "restore"), "invalid parent policy")
        if parent_policy == "restore":
            check(not cache, "parent restore requires an offline DAG")
            check_restore_graph(self.meta, self.events)
        self.parent_policy = parent_policy
        self.replace_owner = parent_policy == "restore" and self.meta["strategy"] != "beam-search"
        self.inspect_ram = parent_policy == "restore" or "hf_input" in self.meta
        self.physical_restores = 0
        self.vm_ids = {}
        self.clock, self.wait, self.verify = clock or Clock(), wait, verify
        self.run_id = run_id or uuid.uuid4().hex
        self.vms, self.snapshots, self.rows, self.failures = {}, {}, {}, {}
        self.permits = asyncio.Semaphore(self.meta["budgets"]["max_live_vms"])
        self.control = control
        self.control_id = identity(control) if control is not None else None
        self.schedule = (list(restore_schedule(self.events, self.meta["strategy"]))
                         if parent_policy == "restore" else self.events)
        if control is not None:
            check(cache, "frozen cache decisions require TVCache")
            self.schedule = controlled_schedule(self.events, control)
        self.cache = ToolCache(self) if cache else None
        self.tool_check = tool_check(self.meta, cache)
        self.tools = []
        self.birth = {}
        self.snapshot_birth = {}
        self.snapshot_life = []
        self.life = []
        self.terminal = {}
        self.cleanup_errors = []
        self.original_feedback = original_feedback
        self.checkpoint_pause_ns = checkpoint_pause_ns

    def elapsed(self):
        return self.clock.now() - self.origin

    async def allocate(self, key, snapshot=None):
        await self.permits.acquire()
        start = self.elapsed()
        try:
            self.vms[key] = (await self.backend.create(self.workload) if snapshot is None
                             else await self.backend.fork(snapshot))
            self.birth[key] = start
            self.physical_restores += int(snapshot is not None)
            self.vm_ids[key] = (self.backend.sandbox_ids[self.vms[key]] if self.ablation
                                else "vm-%06d" % (len(self.life) + len(self.vms)))
        except BaseException:
            self.permits.release()
            raise

    async def retire(self, key):
        if key in self.vms:
            await self.backend.delete(self.vms[key])
            del self.vms[key]
            self.permits.release()
            self.life.append(dict(group_id=key[0], branch_id=key[1], sandbox_id=self.vm_ids.pop(key),
                                  start_ns=self.birth.pop(key), end_ns=self.elapsed()))

    async def milestone(self, label, event):
        if self.monitor is not None:
            await self.monitor.milestone(label, group_id=event["group_id"], branch_id=event["branch_id"],
                                         generation=event["seq"])

    async def command(self, key, p, *, tool=True):
        step = dict(command=p["command"], timeout=p.get("timeout", 180), persistent=True)
        if tool:
            step["output_limit"] = self.meta["budgets"].get("max_tool_output_bytes", 4096)
        return await self.backend.exec(self.vms[key], step)

    async def check_exit(self, key, row):
        # Only a restored VM without a final verifier needs this probe.
        # Its last tool and any snapshot have already finished.
        if self.guest_checks and self.guest_checks.needs_exit_check(row):
            row["exit_guest_capabilities"] = await sample_guest(
                self.backend, self.vms[key], self.guest_checks.memory_mib, self.guest_checks.root(row))

    async def action(self, e, row, key):
        p, kind = e["payload"], e["kind"]
        checkpoint = (key[0], p.get("checkpoint_id"))
        if kind == "ARRIVE":
            await self.clock.until(self.origin + p["arrival_ns"])
            row["arrival_lag_ns"] = self.elapsed() - p["arrival_ns"]
        elif kind == "START":
            if not self.cache:
                await self.allocate(key)
                row["vm_queue_ns"] = self.birth[key] - row["start_ns"]
                row["sandbox_id"] = self.vm_ids[key]
        elif kind == "MODEL_WAIT":
            requested = wait_ns(p, self.wait)
            if not requested:
                row.update(requested_ns=0, actual_ns=0, wake_error_ns=0)
                return
            start = self.clock.now()
            await self.clock.until(start + requested)
            actual = self.clock.now() - start
            row.update(requested_ns=requested, actual_ns=actual, wake_error_ns=actual-requested)
        elif kind == "TOOL":
            if self.cache:
                result = await self.cache.tool(key, e, row)
            else:
                first = key in self.awaiting_first_tool
                if first:
                    self.awaiting_first_tool.remove(key)
                    row["root_io_before"] = self.backend.root_io(self.vms[key])
                result = await self.command(key, p)
                if first:
                    row["root_io_after"] = self.backend.root_io(self.vms[key])
            actual = observation(result)
            row.update(observed=actual, guest_ns=result.get("tool_wall_ns"))
            self.tools.append(dict(event_id=e["event_id"], cache_hit=row.get("cache_hit", False),
                                   result=dict(actual, tool_wall_ns=row["guest_ns"],
                                               guest_tool_cpu_s=result.get("guest_tool_cpu_s"))))
            mismatch = [k for k, value in p["expected"].items() if actual.get(k) != value]
            limit = self.meta["budgets"].get("max_tool_output_bytes", 4096)
            if "feedback_id" in p:
                visible = feedback(result, limit)
                row["feedback_id"] = identity(visible)
                if row["feedback_id"] != p["feedback_id"]:
                    mismatch.append("model feedback")
            row.update(strict_match=not mismatch, semantic_match=not mismatch)
            if mismatch and self.original_feedback is not None and "model feedback" in mismatch:
                row["feedback_change"] = feedback_change(self.original_feedback.get(p["feedback_id"]), visible)
            if self.tool_check == "execution":
                # Ordinary nonzero exits (including exploration) are part of the
                # workload. An unexpected exit invalidates the comparison but
                # still lets us run the remaining commands and the task verifier.
                row["execution_match"] = execution_matches(p["expected"], actual)
                if mismatch:
                    row["different"] = mismatch
                    if self.meta["strategy"] == "oracle-tvcache" and p.get("oracle_shared"):
                        # Retain the mismatch evidence even when execution itself
                        # succeeded. Descendants cannot inherit this result.
                        raise Divergence("shared prefix feedback differs: " + ", ".join(mismatch))
                if actual["timed_out"] or actual["signal"] != p["expected"]["signal"]:
                    raise Divergence("tool timed out or received a different signal")
                return
            if mismatch:
                if result.get("shell_diagnostics"):
                    row["shell_diagnostics"] = result["shell_diagnostics"]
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
                if self.ablation:
                    self.snapshots[checkpoint] = await self.backend.rollout_snapshot(self.vms[key], e, row)
                else:
                    self.snapshots[checkpoint] = await self.backend.snapshot(self.vms[key])
                    if self.parent_policy == "restore":
                        row.update(sandbox_id=self.vm_ids[key], checkpoint_id=checkpoint[1],
                                   snapshot_id=self.snapshots[checkpoint])
                self.snapshot_birth[checkpoint] = self.elapsed()
                if self.guest_checks:
                    from ..vm.root_io import after_seal
                    row["post_seal_io"] = after_seal(self.backend, self.vms[key])
                    if self.inspect_ram:
                        from ..vm.ram import committed_layers
                        row["ram_layers"] = committed_layers(self.backend, self.vms[key], row["snapshot_id"])
                if self.ablation:
                    record_dax(self.backend, self.vms[key], self.snapshots[checkpoint], row)
                await self.milestone("after_setup_ckpt", e)
                if self.checkpoint_pause_ns:
                    start = self.clock.now()
                    await self.clock.until(start + self.checkpoint_pause_ns)
                    row.update(checkpoint_pause_requested_ns=self.checkpoint_pause_ns,
                               checkpoint_pause_ns=self.clock.now() - start)
                if self.replace_owner:
                    await self.check_exit(key, row)
                    start = self.elapsed()
                    await self.retire(key)
                    end = self.elapsed()
                    row["parent_retire"] = dict(run_id=self.run_id, event_id=e["event_id"] + ":retire",
                                                kind="RETIRE", group_id=key[0], branch_id=key[1],
                                                turn_id=e["turn_id"], sandbox_id=row["sandbox_id"],
                                                start_ns=start, end_ns=end, elapsed_ns=end-start, status="PASS")
        elif kind == "FORK":
            await self.allocate(key, self.snapshots[checkpoint])
            row["vm_queue_ns"] = self.birth[key] - row["start_ns"]
            if self.ablation or self.parent_policy == "restore":
                row.update(checkpoint_id=checkpoint[1], snapshot_id=self.snapshots[checkpoint],
                           sandbox_id=self.vm_ids[key], parent_branch_id=p["parent_branch_id"],
                           parent_turn_id=p["parent_turn_id"])
            if self.ablation:
                if hasattr(self.backend, "root_io"):
                    self.awaiting_first_tool.add(key)
                record_dax(self.backend, self.vms[key], self.snapshots[checkpoint], row)
                if self.guest_checks and self.inspect_ram:
                    from ..vm.ram import committed_layers, ram_backing
                    row["ram_backing"] = ram_backing(self.backend, self.vms[key])
                    if self.meta["strategy"] == "bpo":
                        # The trunk can be the last user of a RAM device. Its
                        # successors must reopen the same immutable layer chain.
                        owner, _ = self.guest_checks.snapshots[row["snapshot_id"]]
                        sid, = [s for s, name in self.backend.sandbox_ids.items()
                                if name == owner["sandbox_id"]]
                        row["ram_layers"] = committed_layers(self.backend, sid, row["snapshot_id"])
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
            result = await self.command(key, p, tool=False)
            if kind == "VERIFY":
                row["verifier"] = verifier_summary(result)
                if self.guest_checks:
                    row["guest_capabilities"] = await sample_guest(
                        self.backend, self.vms[key], self.guest_checks.memory_mib,
                        self.guest_checks.root(row))
            if result.get("timed_out") or result["exit_code"] in (124, 126, 127):
                raise RuntimeError("verifier unavailable or timed out")
            score = int(result["exit_code"] == 0)
            field = "task_reward" if kind == "VERIFY" else "score"
            row[field] = score
            if kind == "VERIFY":
                self.terminal[key].update(task_reward=score)
                if self.measure_rewards:
                    if result.get("signal") or result["exit_code"] < 0:
                        raise RuntimeError("verifier interrupted")
                    row["reward_matches_capture"] = score == p[field]
                    return
                expected = p.get("verifier", {})
                if "exit_code" in expected and row["verifier"]["exit_code"] != expected["exit_code"]:
                    raise Divergence("verifier exit differs")
                if "pytest" in expected and row["verifier"].get("pytest") != expected["pytest"]:
                    raise Divergence("pytest result differs")
            if score != p[field]:
                raise Divergence(field + " differs")
        elif kind == "RETIRE":
            if key in self.vms:
                row["sandbox_id"] = self.vm_ids[key]
                await self.milestone("before_final_retire", e)
                if key not in self.failures:
                    await self.check_exit(key, row)
            await self.retire(key)
            if self.cache:
                self.cache.retire(key)
        elif kind == "RELEASE" and checkpoint in self.snapshots:
            if self.ablation or self.parent_policy == "restore":
                row.update(checkpoint_id=checkpoint[1], snapshot_id=self.snapshots[checkpoint])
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
        if "parent_cut" in e:
            self.rows[e["parent_cut"]]["parent_restore"] = row
        # Failed branches still retire and release. A failed sibling need not poison its peers.
        blocked = next((dep for dep in e["after"] if self.rows[dep]["status"] != "PASS"), None)
        if blocked and e["kind"] not in ("RETIRE", "RELEASE"):
            self.failures.setdefault(key, blocked)
        try:
            if key in self.failures and e["kind"] not in ("RETIRE", "RELEASE"):
                row.update(status="BLOCKED", cause=self.failures[key])
            else:
                await self.action(e, row, key)
                if self.guest_checks:
                    self.guest_checks.visit(row, record=True)
                if self.control is not None and eid in self.control:
                    if decision_fields(row) != self.control[eid]:
                        raise Divergence("controlled cache decision differs")
        except asyncio.CancelledError as exc:
            row.update(status="CANCELLED", **exception_details(exc))
            raise
        except Exception as exc:
            self.failures.setdefault(key, eid)
            row.update(status="DIVERGED" if isinstance(exc, Divergence) else "ERROR", reason=str(exc),
                       **exception_details(exc))
            if self.guest_checks and e["kind"] in ("START", "FORK", "SNAPSHOT", "VERIFY"):
                raise
            if e["kind"] == "SNAPSHOT" and getattr(self.backend, "guest_drop", False) is True:
                # A partially executed intervention cannot be retried or continued.
                raise
            if (e["kind"] == "RETIRE" or (e["kind"] == "SNAPSHOT" and self.parent_policy == "restore")) and key in self.vms:
                # The VM still holds its permit. Stop queued allocations and let
                # run() retry cleanup after the other tasks have drained.
                raise
        finally:
            row["end_ns"] = self.elapsed()
            row["elapsed_ns"] = row["end_ns"] - row["start_ns"]

    def failure_diagnostics(self):
        """Interrupted runs have no full receipt. Never synthesize completed events."""
        keys = ("event_id", "kind", "group_id", "branch_id", "turn_id", "status", "start_ns",
                "elapsed_ns", "error_type", "rpc_phase", "shell_diagnostics", "guest_drop",
                "guest_capabilities", "guest_config_id", "dax", "post_seal_io")
        interrupted = [{k: row[k] for k in keys if k in row} for row in self.rows.values()
                       if row["status"] in ("CANCELLED", "ERROR", "DIVERGED")]
        details = dict(started_events=len(self.rows), scheduled_events=len(self.schedule),
                       interrupted=interrupted, cleanup_error_count=len(self.cleanup_errors))
        if self.guest_checks:
            details.update(guest_capabilities=self.guest_checks.capabilities, vms=self.guest_checks.vms)
        return details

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
        if self.ablation and self.backend.session.profile.get("fair"):
            self.guest_checks = GuestChecks(self.backend.vm_evidence, self.backend.capabilities,
                                            workload["spec"]["memory_mib"],
                                            self.backend.session.profile["build_flavor"] == "upstream",
                                            check_exits=self.parent_policy == "restore" and "hf_input" not in self.meta)
        self.origin = self.clock.now()
        tasks = {}
        try:
            for event in self.schedule:
                deps = [tasks[dep] for dep in event["after"]]
                tasks[event["event_id"]] = asyncio.create_task(self.consume(event, deps))
            # Older traces omit wall_seconds. An explicit null has no deadline.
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
        physical = physical_events(rows)
        totals = defaultdict(int)
        for row in physical:
            totals[row["kind"]] += row["elapsed_ns"] - row.get("parent_retire", {}).get("elapsed_ns", 0)
            if row.get("execution_match") is False and row["status"] == "PASS":
                row.update(status="DIVERGED", reason="tool exit differs")
        first = min((r for r in physical if r["status"] in ("DIVERGED", "ERROR")),
                    key=lambda r: r["end_ns"], default=None)
        errors = any(r["status"] == "ERROR" for r in physical) or self.cleanup_errors
        completed = [t for t in self.terminal.values() if t["sample"]]
        missing = [(t["group_id"], t["branch_id"]) for t in completed if self.verify and t["task_reward"] is None]
        equivalent = first is None and not self.failures and not self.cleanup_errors and not missing
        normalized = [r["event_id"] for r in rows if r.get("normalized_fields")]
        tools = [r for r in rows if r["kind"] == "TOOL"]
        changed = [r["event_id"] for r in tools if r.get("strict_match") is False]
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
        pause_ns = sum(r.get("checkpoint_pause_ns", 0) for r in rows)
        return dict(status="PASS" if equivalent else "FAIL", mode=self.meta["strategy"], trace_version=2,
                    parent_policy=self.parent_policy, physical_restores=self.physical_restores,
                    damon_exit_checks=bool(self.guest_checks and self.guest_checks.check_exits),
                    checkpoint_pause_ns=self.checkpoint_pause_ns,
                    run_id=self.run_id, events_sha256=self.meta["events_sha256"], elapsed_ns=elapsed,
                    infra_status="error" if errors else "ok", replay_equivalent=equivalent,
                    strict_equivalent=equivalent and not changed, normalized_event_ids=normalized,
                    tool_check=self.tool_check, unverified_branches=missing,
                    planned_tools=len(tools), returned_tools=len(self.tools),
                    different_tool_ids=changed,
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
                                vm_queue_ns=sum(r.get("vm_queue_ns", 0) for r in physical),
                                checkpoint_pause_ns=pause_ns,
                                lifecycle_ns=sum(totals[k] for k in ("START", "FORK", "SNAPSHOT", "RETIRE", "RELEASE")) - pause_ns,
                                monitor_pause_ns=self.monitor.monitor_pause_ns if self.monitor else 0,
                                wait_requested_ns=sum(r.get("requested_ns", 0) for r in rows),
                                wait_actual_ns=sum(r.get("actual_ns", 0) for r in rows)))
