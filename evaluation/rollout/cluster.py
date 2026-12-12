"""Schedule complete, sealed rollout groups on one backend, with no model client."""
import asyncio
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from functools import cache, cached_property
import json
from pathlib import Path
import uuid

from .events import canonical, check, identifier, identity, load_campaign, number
from .replay import Clock, Replay, wait_ns


def _beam_width(events):
    """Live candidates held for a common decision cannot release their slots early."""
    branches, live, width = {}, set(), 1
    for e in events:
        name = branches[e["event_id"]] = e["branch_id"]
        if e["kind"] in ("START", "FORK"):
            live.add(name)
        elif e["kind"] == "RETIRE":
            live.remove(name)
        elif e["kind"] in ("SELECT", "PRUNE"):
            width = max(width, len(live & {branches[d] for d in e["after"]}))
    return width


@dataclass(frozen=True)
class _Group:
    meta: dict
    events: tuple
    campaign_identity: str
    arrival_ns: int
    first_ns: int
    predecessors: dict
    beam_width: int

    @property
    def name(self):
        return self.events[0]["group_id"]

    @property
    def key(self):
        # Only the monitor and summary keys need a namespace. Keep trace IDs intact.
        return canonical([self.meta["campaign_id"], self.name]).decode()

    def describe(self):
        fields = ("campaign_id", "task_id", "source", "strategy", "events_sha256")
        return dict({k: self.meta[k] for k in fields}, campaign_identity=self.campaign_identity,
                    group_id=self.name, arrival_ns=self.arrival_ns, first_recorded_arrival_ns=self.first_ns,
                    predecessors=self.predecessors, event_count=len(self.events), beam_width=self.beam_width)

    def local_dag(self):
        # Prior-group release barriers are awaited by the scheduler before admission.
        # Only these already-consumed edges are external to Replay's task dictionary.
        return [dict(e, after=[d for d in e["after"] if d not in self.predecessors])
                if e["kind"] == "ARRIVE" and self.predecessors else e for e in self.events]


@dataclass(frozen=True)
class Mix:
    arrival_source: str
    max_live_vms: int
    max_active_groups: int
    groups: tuple

    @property
    def campaigns(self):
        return tuple((g.meta, g.events) for g in self.groups)

    @cached_property
    def events_sha256(self):
        return identity([(g.meta["campaign_id"], g.meta["events_sha256"], g.name) for g in self.groups])

    @property
    def max_active_beams(self):
        # A beam waiting on a score may already hold width-1 VMs. Keep at
        # least one slot eventually available to complete a decision.
        width = max(g.beam_width for g in self.groups)
        if width == 1:
            return self.max_active_groups
        return min(self.max_active_groups, (self.max_live_vms-1) // (width-1))

    def describe(self):
        counts = Counter(g.meta["task_id"] for g in self.groups)
        return dict(mode="cluster-mix", arrival_source=self.arrival_source,
                    max_live_vms=self.max_live_vms, max_active_groups=self.max_active_groups,
                    max_active_beams=self.max_active_beams,
                    task_counts=dict(counts), task_proportions={k: v / len(self.groups) for k, v in counts.items()},
                    groups=[g.describe() for g in self.groups])

    def timing(self, wait="recorded"):
        # Ideal lower bound before any contention for groups or VMs.
        total, released = 0, []
        for g in self.groups:
            gate = max((released[i] for i in g.predecessors.values()), default=0)
            finish = {}
            for e in g.events:
                ready = max((finish.get(d, gate) for d in e["after"]), default=gate)
                if e["kind"] == "ARRIVE":
                    ready = max(ready, gate, g.arrival_ns + e["payload"]["arrival_ns"] - g.first_ns)
                duration = wait_ns(e["payload"], wait) if e["kind"] == "MODEL_WAIT" else 0
                finish[e["event_id"]] = ready + duration
                total += duration
            released.append(max(finish.values()))
        return dict(wait_ns=total, critical_path_ns=max(released))

    def plan(self, workloads):
        plan = self.describe()
        check(len(workloads) == len(self.groups), "one workload required per scheduled group")
        for g, w, row in zip(self.groups, workloads, plan["groups"]):
            spec = dict(task_id=g.meta["task_id"], image=g.meta["image"], branch_type=g.meta["strategy"],
                        **g.meta["resources"])
            check(w["spec"] == spec and w["input_digest"] == g.meta["events_sha256"]
                  and w["bootstrap"] == g.meta.get("bootstrap", []) and w["env"] == g.meta.get("env", {})
                  and w["cwd"] == g.meta.get("cwd", "/")
                  and [u["destination"] for u in w["uploads"]] ==
                  [u["destination"] for u in g.meta.get("uploads", [])], "group workload differs from campaign")
            row["workload"] = w
        return plan


def load_mix(path):
    """Read an ordered arrival table. Relative campaign paths are local to the table."""
    path = Path(path)
    table = json.loads(path.read_bytes())
    check(isinstance(table, dict) and set(table) ==
          {"arrival_source", "max_live_vms", "max_active_groups", "groups"}, "invalid cluster-mix table")
    check(table["arrival_source"] in ("synthetic", "recorded"), "declare synthetic or recorded arrivals")
    for key in ("max_live_vms", "max_active_groups"):
        check(number(table[key], key) > 0, key + " must be positive")
    rows = table["groups"]
    check(isinstance(rows, list) and len(rows) >= 2, "cluster-mix requires at least two groups")
    known, scheduled = {}, {}

    @cache
    def read(campaign):
        meta, events = load_campaign(campaign)
        check(meta["strategy"] != "cluster-mix", "a mix is a schedule, not a source campaign")
        cid = meta["campaign_id"]
        stamp = identity(meta)
        check(known.setdefault(cid, stamp) == stamp, "ambiguous campaign_id")
        by_group, owner, last = defaultdict(list), {}, {}
        for e in events:
            gid = owner[e["event_id"]] = e["group_id"]
            by_group[gid].append(e)
            last[gid, e["branch_id"]] = e["event_id"]
        return meta, stamp, by_group, owner, set(last.values())

    groups = []
    for row in rows:
        check(isinstance(row, dict) and set(row) == {"campaign", "group_id", "arrival_ns"},
              "expected campaign, group_id and arrival_ns")
        arrival = number(row["arrival_ns"], "arrival_ns")
        check(not groups or arrival >= groups[-1].arrival_ns, "arrival table must be ordered")
        source = (path.parent / identifier(row["campaign"], "campaign")).resolve()
        meta, stamp, by_group, owner, final = read(source)
        check(not groups or groups[0].meta["source"] == meta["source"], "cannot mix fixtures with live samples")
        cid, gid = meta["campaign_id"], identifier(row["group_id"], "group_id")
        check(gid in by_group, "unknown group_id")
        check((cid, gid) not in scheduled, "duplicate frozen group")
        events = tuple(by_group[gid])
        predecessors = {}
        for e in events:
            for dep in e["after"]:
                if owner[dep] != gid:
                    check(e["kind"] == "ARRIVE" and dep in final, "unsupported cross-group dependency")
                    check((cid, owner[dep]) in scheduled, "missing or out-of-order predecessor group")
                    predecessors[dep] = scheduled[cid, owner[dep]]
        first = min(e["payload"]["arrival_ns"] for e in events if e["kind"] == "ARRIVE")
        width = _beam_width(events) if meta["strategy"] == "beam-search" else 1
        check(width <= table["max_live_vms"], "insufficient VM slots for a beam decision")
        scheduled[cid, gid] = len(groups)
        groups.append(_Group(meta, events, stamp, arrival, first, predecessors, width))
    return Mix(table["arrival_source"], table["max_live_vms"], table["max_active_groups"], tuple(groups))


class _GroupReplay(Replay):
    """Each group has its own shell inputs, snapshots, failures and branch namespace."""

    def __init__(self, cluster, group):
        super().__init__(cluster.backend, (group.meta, group.local_dag()), wait=cluster.wait,
                         monitor=cluster.monitor, verify=cluster.verify, clock=cluster.clock)
        self.group = group
        self.deadline = cluster.origin + group.arrival_ns
        self.local, self.permits = self.permits, cluster.permits

    async def allocate(self, key, snapshot=None):
        # Avoid consuming a global VM slot while waiting on the campaign's own cap.
        await self.local.acquire()
        try:
            await super().allocate(key, snapshot)
        except BaseException:
            self.local.release()
            raise

    async def retire(self, key):
        if key in self.vms:
            await super().retire(key)
            self.local.release()

    async def milestone(self, label, event):
        if self.monitor is not None:
            await self.monitor.milestone(label, group_id=self.group.key, branch_id=event["branch_id"],
                                         generation=event["seq"])

    async def action(self, e, row, key):
        if e["kind"] == "ARRIVE":
            # Preserve inter-branch offsets even when admission was delayed.
            due = self.deadline + e["payload"]["arrival_ns"] - self.group.first_ns
            await self.clock.until(due)
            row["arrival_lag_ns"] = self.clock.now() - due
            return
        await super().action(e, row, key)
        if e["kind"] in ("START", "FORK"):
            row["vm_queue_ns"] = self.birth[key] - row["start_ns"]


class ClusterReplay:
    def __init__(self, backend, mix, *, wait="recorded", monitor=None, verify=True, clock=None):
        self.backend, self.mix, self.wait = backend, mix, wait
        self.monitor, self.verify, self.clock = monitor, verify, clock or Clock()
        self.permits = asyncio.Semaphore(mix.max_live_vms)
        self.slots = asyncio.Semaphore(mix.max_active_groups)
        self.beams = asyncio.Semaphore(mix.max_active_beams)

    async def run(self, workload, plan):
        workloads = [r["workload"] for r in plan["groups"]]
        check(plan == self.mix.plan(workloads), "cluster plan changed")
        tasks = []
        self.origin = self.clock.now()

        async def member(g, w, dispatched):
            engine = _GroupReplay(self, g)
            for index in sorted(set(g.predecessors.values())):
                _, previous = await tasks[index]
                failed = {e["event_id"] for e in previous["events"] if e["status"] != "PASS"}
                for e in g.events:
                    if e["kind"] == "ARRIVE":
                        for dep in e["after"]:
                            if dep in failed:
                                engine.failures[g.name, e["branch_id"]] = dep
            ready = self.clock.now() - self.origin
            async with (self.beams if g.beam_width > 1 else nullcontext()), self.slots:
                result = await engine.run(w)
                admitted = engine.origin - self.origin
                return dict(first_arrival_ns=dispatched, arrival_lag_ns=dispatched-g.arrival_ns,
                            dependency_wait_ns=ready-dispatched, admitted_ns=admitted, queue_ns=admitted-dispatched,
                            released_ns=self.clock.now()-self.origin), result

        async with asyncio.TaskGroup() as pool:
            for g, w in zip(self.mix.groups, workloads):
                await self.clock.until(self.origin + g.arrival_ns)
                tasks.append(pool.create_task(member(g, w, self.clock.now()-self.origin)))
        elapsed = self.clock.now() - self.origin
        return self.summarize([t.result() for t in tasks], elapsed)

    def summarize(self, runs, elapsed):
        # Map measured offsets to one monotonic clock. Event IDs and run IDs
        # remain local to their original group, including repeated names like g0/e0.
        fields = ("events", "tools", "vm_lifetimes", "snapshot_lifetimes", "terminal")
        rows = {name: [] for name in fields}
        counts, kinds, groups, errors = Counter(), Counter(), {}, []
        totals = ("expected_rollouts", "completed_rollouts", "verified_rollouts", "successful_rollouts")
        timing = Counter()
        for g, (admission, result) in zip(self.mix.groups, runs):
            offset = admission["admitted_ns"]
            ids = dict(campaign_id=g.meta["campaign_id"], group_id=g.name, run_id=result["run_id"])
            for field in fields:
                for item in result[field]:
                    row = dict(ids, **item)
                    for key in ("start_ns", "end_ns"):
                        if key in row:
                            row[key] += offset
                    rows[field].append(row)
            end = result["last_terminal_ns"]
            groups[g.key] = dict(g.describe(), **admission, run_id=result["run_id"],
                                 status=result["status"], infra_status=result["infra_status"],
                                 feedback_policy=result["feedback_policy"],
                                 strict_equivalent=result["strict_equivalent"],
                                 normalized_event_ids=result["normalized_event_ids"],
                                 first_branch_arrival_ns=offset + result["groups"][g.name]["first_arrival_ns"],
                                 last_terminal_ns=offset + end if end is not None else None,
                                 duration_ns=offset + end - admission["first_arrival_ns"] if end is not None else None,
                                 **{k: result[k] for k in totals})
            counts.update({k: result[k] for k in totals})
            kinds.update(result["timing"]["by_kind_ns"])
            timing.update({k: result["timing"][k] for k in
                           ("tool_wall_ns", "lifecycle_ns", "wait_requested_ns", "wait_actual_ns")})
            errors.extend(dict(ids, reason=error) for error in result["cleanup_errors"])
        timing.update(vm_queue_ns=sum(e.get("vm_queue_ns", 0) for e in rows["events"]),
                      group_queue_ns=sum(g["queue_ns"] for g in groups.values()),
                      monitor_pause_ns=self.monitor.monitor_pause_ns if self.monitor else 0)
        first = min((e for e in rows["events"] if e["status"] in ("ERROR", "DIVERGED")),
                    key=lambda e: e["end_ns"], default=None)
        equivalent = all(r["replay_equivalent"] for _, r in runs)
        infra_ok = all(r["infra_status"] == "ok" for _, r in runs)
        vm = [(r["start_ns"], r["end_ns"]) for r in rows["vm_lifetimes"]]
        active = [(g["admitted_ns"], g["released_ns"]) for g in groups.values()]
        return dict(status="PASS" if equivalent else "FAIL", mode="cluster-mix", trace_version=2,
                    run_id=uuid.uuid4().hex, events_sha256=self.mix.events_sha256, elapsed_ns=elapsed,
                    infra_status="ok" if infra_ok else "error", replay_equivalent=equivalent,
                    strict_equivalent=equivalent and all(r["strict_equivalent"] for _, r in runs),
                    schedule=self.mix.describe(), groups=groups, first_difference=first, cache=None,
                    last_terminal_ns=max((r["end_ns"] for r in rows["terminal"]), default=None),
                    cleanup_errors=errors, timing=dict(timing, by_kind_ns=dict(kinds)),
                    peak_live_vms=_peak(vm), mean_live_vms=sum(b-a for a, b in vm)/max(1, elapsed),
                    peak_active_groups=_peak(active), mean_active_groups=sum(b-a for a, b in active)/max(1, elapsed),
                    **counts, **rows)


def _peak(intervals):
    live = peak = 0
    for _, delta in sorted(point for a, b in intervals for point in ((a, 1), (b, -1))):
        live += delta
        peak = max(live, peak)
    return peak
