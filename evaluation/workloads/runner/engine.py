"""Capture bounded, barrier-separated waves and replay physical operations verbatim."""

import asyncio
import json
import re
import time
import uuid
from pathlib import Path

from evaluation.workloads.common.sampling import flash
from evaluation.workloads.tasks.c4 import space as c4_space
from evaluation.workloads.tasks.cython import functions
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.vm.damon import GuestChecks, sample_guest
from evaluation.workloads.runner.vm.dax_evidence import record_dax, record_prior_upper, validate_dax
from evaluation.workloads.runner.vm.host_source import check_handoff
from evaluation.workloads.runner.vm.ram import audit_ram, committed_layers, ram_backing
from evaluation.workloads.runner.vm.root_io import after_seal

from .backends import BATCHED_REPORT_BUILD, CLEAR_BUILD, STATIC, UPSTREAM
from .residency import ram_state, sealed

LIMIT = 24576
# Restrict substitutions to complete runner summary lines. A clock-like value
# in an assertion, a test count or a compiler diagnostic remains significant.
DURATION = re.compile(
    r"(?m)^((?:Ran [0-9]+ tests? in |test result: (?:ok|FAILED)\..*; finished in |"
    r"(?:=+ )?[0-9]+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?)"
    r"(?:, [0-9]+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?))* in |"
    r"\s*Finished .*target\(s\) in ))[0-9]+\.[0-9]+s( =+)?$"
)


def rollout_shell(graph):
    """An independent rollout check uses the same literal feedback and scoring as the full run."""
    return graph.get("strategy", "").startswith("rollout-") or graph.get("record_type") == "rollout-check"


def c4_frontier(source):
    return source.get("task") == "c4" and source.get("schedule") in flash.FOUR_WAY


def observable(result, *, command=None, verbatim=False):
    """Normalize timing noise. Raw stdout and stderr stay in the private receipt."""
    view = {
        k: result.get(k)
        for k in (
            "exit_code",
            "signal",
            "timed_out",
            "shell_state_id",
            "stdout_truncated",
            "stderr_truncated",
            "stdout",
            "stderr",
        )
    }
    if verbatim:
        if "subshell" in result:
            view["subshell"] = result["subshell"]
        for field in ("c4_scripts", "c4_frontier"):
            if field in result:
                view[field] = result[field]
        for stream in ("stdout", "stderr"):
            if stream + "_sha256" in result:
                view[stream + "_sha256"] = result[stream + "_sha256"]
            if view[stream + "_truncated"] or stream + "_sha256" in result:
                view[stream + "_bytes"] = result[stream + "_bytes"]
        return view
    for stream in ("stdout", "stderr"):
        view[stream] = DURATION.sub(r"\1<duration>\2", view[stream])
        view[stream] = re.sub(
            r"(?m)^(self = <xarray\.tests\.test_dataset\.TestDataset object at )0x[0-9a-f]+>$",
            r"\1<address>>", view[stream],
        )
        # pytest includes the ASLR address of NumPy's comparison closure.
        view[stream] = re.sub(
            r"(?m)^(args = \(<function assert_allclose\.<locals>\.compare at )"
            r"0x[0-9a-f]+(>, array\()",
            r"\1<address>\2",
            view[stream],
        )
        if result.get(stream + "_truncated"):
            view[stream + "_bytes"] = result[stream + "_bytes"]
    return view


def graph_id(graph):
    return identity({k: v for k, v in graph.items() if k != "digest"})


def validate(graph):
    check(graph["schema"] == 1 and graph["digest"] == graph_id(graph), "changed graph")
    cuts, names, depth = {}, set(), 0
    for wave in graph["waves"]:
        check(0 < len(wave["paths"]) <= graph["capacity"], "bad wave")
        fresh = {}
        for path in wave["paths"]:
            parent = path["parent"]
            check(
                path["id"] not in names and (parent is None or parent in cuts), "unknown or live parent"
            )
            names.add(path["id"])
            for op in path["ops"]:
                check(op["kind"] in ("TOOL", "SCORE", "WAIT", "VERIFY", "ARTIFACT"), "bad action")
                if "replay_expected" in op:
                    check(graph.get("strategy", "").startswith("rollout-"), "unexpected timing fallback")
                if op["kind"] != "WAIT":
                    if graph.get("digests_only"):
                        check(
                            re.fullmatch("[a-f0-9]{64}", op["expected"])
                            and type(op["status"]) is int
                            and "feedback" not in op,
                            "missing feedback digest",
                        )
                    else:
                        check(op["expected"] == identity(op["feedback"]), "changed feedback")
                else:
                    check(op["ns"] >= 0, "negative wait")
            if path["save"]:
                check(path["save"] == path["id"], "reused cut")
                fresh[path["save"]] = cuts.get(parent, 0) + 1
                depth = max(depth, fresh[path["save"]])
            check(
                not path["save"] or not any(o["kind"] == "VERIFY" for o in path["ops"]),
                "verifier in prefix",
            )
        cuts.update(fresh)
        for label in wave["release"]:
            check(label in cuts, "double release")
            del cuts[label]
    check(names and not cuts, "missing paths or leaked snapshots")
    if graph.get("strategy") == "rollout-single":
        from evaluation.workloads.common.graphs.suffix import audit
    elif str(graph.get("strategy", "")).startswith("rollout-"):
        from evaluation.workloads.common.sampling.rollout import audit
    else:
        raise ValueError("unsupported replay strategy")
    audit(graph)
    return depth


class PathRun:
    def __init__(self, engine, path):
        self.e, self.path, self.b = engine, path, engine.backend
        self.name, self.parent = path["id"], path["parent"]
        self.first = self.parent is not None

    def event(self, kind, *, start_ns=None, **values):
        row = dict(
            kind=kind,
            group_id="opt",
            branch_id=self.name,
            start_ns=self.e.now() if start_ns is None else start_ns,
            event_id=f"e{len(self.e.rows)}",
            **values,
        )
        self.e.rows.append(row)
        return row

    def end(self, row):
        row["end_ns"] = self.e.now()
        row["elapsed_ns"] = row["end_ns"] - row["start_ns"]
        row["sandbox_id"] = self.vm
        self.e.checks.visit(row, record=True)

    async def start(self):
        row = self.event("FORK" if self.parent else "START")
        if self.parent:
            snap = self.e.handles[self.parent]
            self.sid = await self.b.fork(snap)
        else:
            work = self.e.work
            if hasattr(self.e.probe, "prepare"):
                work = self.e.probe.prepare(work)
            source = self.e.graph.get("source", self.e.graph)
            if source.get("scope") == "maven-fork" or source.get("protocol"):
                # AgentENV still forwards DNS in internet-disabled VMs. Pin
                # glibc's resolver in the guest shell only. A warm upstream
                # cache must not turn an unknown host into a refused socket.
                row["resolver_options"] = "attempts:0"
                work = dict(work, env=dict(work.get("env", {}), RES_OPTIONS=row["resolver_options"]))
            target = self.b.session.target
            if self.e.replay and source.get("task") == "pdf" and target["backend"] != UPSTREAM:
                from evaluation.workloads.tasks.pdf import loopback
                if loopback.applies(source):
                    # Upstream pivot-init already populates /etc/hosts. The integrated
                    # guest needs the equivalent loopback records on this one image.
                    work = dict(work, bootstrap=[*work["bootstrap"], loopback.INSTALL])
                    row["empty_hosts_sha256"] = loopback.DIGEST
            if "shell_limit" in source and self.e.replay:
                row["shell_limit"] = source["shell_limit"]
                work = dict(work, shell_limit=row["shell_limit"])
            if c4_frontier(source):
                work = dict(work, c4_frontier="watch" if source["schedule"] == flash.DESIGNED else True)
            if flash.maven_graph(source):
                settings = flash.maven_settings()
                check(all(source["limits"][k] == v for k, v in settings.items()), "changed Maven process defaults")
                row["shell_limit"] = settings["process_limit"]
                row["shell_env_id"] = identity(settings["shell_env"])
                work = dict(work, shell_limit=row["shell_limit"], env={**work["env"], **settings["shell_env"]})
            self.sid = await self.b.create(work)
            switches = self.e.switches
            designed = source.get("schedule") == flash.DESIGNED
            build = target.get("optimization_build")
            if (not switches and target.get("backend") == STATIC
                    and (build == CLEAR_BUILD or designed and build == BATCHED_REPORT_BUILD)):
                # Both S variants incur exactly one independent write/readback.
                switches = {"clear_cache": "N"}
            for key, value in switches.items():
                check(
                    (
                        key in ("count_writes", "full_overwrite", "handoff_changed_only",
                                "dirty_gaps", "demand_batch", "discard_handoff", "clear_cache")
                        and value in ("Y", "N")
                    )
                    or (key == "handoff_mode" and value in ("0", "2", "3"))
                    or (key == "handoff_min_pages" and value in ("0", "16")),
                    "invalid experimental switch",
                )
                file = "/sys/module/native_cache/parameters/" + key
                reply = await self.b.command(
                    "exec", self.sid, "--", "sh", "-c", f"echo {value} > {file} && cat {file}"
                )
                check(reply["stdout"].strip() == value, "knob readback failed")
        self.vm = self.b.sandbox_ids[self.sid]
        if self.parent:
            row.update(
                snapshot_id=snap,
                parent_branch_id=self.parent,
                ram_backing=ram_backing(self.b, self.sid),
                checkpoint_id=self.parent,
                ram_layers=self.e.saves[self.parent]["ram_layers"],
            )
            record_dax(self.b, self.sid, snap, row)
            row["residency"] = self.e.residency(self.parent)
        self.end(row)
        self.start_ns = row["start_ns"]
        if self.e.probe:
            await self.e.probe.start(self)

    async def operation(self, op):
        kind = op["kind"]
        source = self.e.graph.get("source", self.e.graph)
        start_ns = self.e.now()
        before = verifier_sha256 = None
        try:
            if kind == "VERIFY" and source.get("schedule") == flash.DESIGNED:
                from evaluation.workloads.common.contracts import private_input, task_spec
                base = self.e.out.parents[3 if self.e.replay else 2]
                verifier = private_input(base, source["task"])
                if verifier:
                    before = self.b.root_io(self.sid)
                    await self.b.command("upload", self.sid, verifier, "/opt/asb-input/" + verifier.name)
                    verifier_sha256 = task_spec(source["task"])["private"][1]
        finally:
            # Other branches can dispatch during upload. Keep their event order
            # while charging the full transfer to VERIFY, including its root I/O.
            row = self.event(kind, start_ns=start_ns, index=len(self.path["ops"]))
        if kind == "WAIT":
            if self.e.replay and self.e.wait == "recorded":
                await asyncio.sleep(op["ns"] / 1e9)
            result = None
        else:
            if self.e.probe:
                await self.e.probe.before(self, op, row)
            if before is None:
                before = self.b.root_io(self.sid)
            step = dict(command=op["command"], timeout=op["timeout"], persistent=True, output_limit=LIMIT)
            if verifier_sha256:
                row["verifier_sha256"] = verifier_sha256
            if kind == "TOOL" and source.get("shell_policy"):
                step["guard"] = True
            if source.get("protocol"):
                step["digest"] = True
                if source.get("schedule"):
                    step["output_limit"] = source["limits"]["feedback_policy"]["capture_bytes"]
            if kind == "TOOL" and source.get("scope") == "c4-fork":
                step["c4_scripts"] = True
            if kind == "TOOL" and c4_frontier(source):
                step["c4_frontier"] = True
            reader = getattr(self.e, "runtime_reader", None)
            if reader and "functions" in reader and op.get("expected") == functions.LONG:
                step["output_limit"] = functions.FULL
            if self.e.replay and c4_space.selected(source, op) or reader and op.get("expected") in reader.get("available", {}):
                step["root_space"] = True
            if not self.e.replay and (source.get("scope") == "maven-fork" or source.get("protocol")):
                # Persist intent before the RPC. An unmatched entry cannot authorize a retry.
                with (self.e.out / "dispatch.jsonl").open("ab") as log:
                    log.write(canonical(dict(event=row["event_id"], branch=self.name, **op)) + b"\n")
            # Failed-attempt audit uses this field as the dispatch marker.
            row["before"] = before
            try:
                result = await self.b.exec(self.sid, step)
            except BaseException as error:
                if not self.e.replay and rollout_shell(self.e.graph):
                    # Only the private unfinished wave may contain a command. Event rows
                    # are printed on failure. No reply means no completed op or status.
                    from .vm.transport import ShellExited
                    self.path["interrupted"] = dict(
                        event=row["event_id"], kind=kind, command=op["command"],
                        timeout=op["timeout"], stdin=op["stdin"],
                        shell_diagnostics=error.shell_diagnostics if isinstance(error, ShellExited) else None,
                    )
                    row["interrupted_sha256"] = identity(self.path["interrupted"])
                raise
            row["after"] = self.b.root_io(self.sid)
            raw = dict(result)
            row["exit_code"] = result["exit_code"]
            row["guest_cpu_s"] = result.get("guest_tool_cpu_s")
            if self.first and kind == "TOOL":
                row["restore_to_first_ns"] = self.e.now() - self.start_ns
                self.first = False
            if self.e.probe:
                await self.e.probe.after(self, op, row, result)
            observed = observable(result, command=op["command"], verbatim=rollout_shell(self.e.graph))
            with (self.e.out / "feedback.jsonl").open("ab") as f:
                f.write(
                    canonical(
                        dict(
                            branch=self.name,
                            event=row["event_id"],
                            command=op["command"],
                            expected=op.get("feedback"),
                            actual=raw,
                        )
                    )
                    + b"\n"
                )
            if self.e.replay and source.get("protocol"):
                from evaluation.workloads.common.replay.replay import GUEST_RULE, verify_operation
                guest = None
                if op.get("replay_rules") == [GUEST_RULE]:
                    guest = self.b.session.target["backend"], self.e.checks.root(row)["isolation"]["token"]
                elif step.get("root_space"):
                    guest = result.get("root_available_kib")
                verify_operation(self.e.out, self.e.graph, op, observed, row, guest=guest,
                                 runtime=getattr(self.e, "runtime_reader", None))
            elif self.e.replay:
                if "replay_expected" in op and self.e.graph.get("strategy", "").startswith("rollout-"):
                    from evaluation.workloads.common.replay.replay import compare_feedback
                    observed = compare_feedback(self.e.graph, observed)
                row["feedback_id"] = identity(observed)
                check(not result.get("timed_out"), "tool timed out")
                check(
                    op.get("replay_expected", op["expected"]) == row["feedback_id"]
                    and op.get("status", result["exit_code"]) == result["exit_code"],
                    f"first divergence at {self.name} {row['event_id']}",
                )
            else:
                row["feedback_id"] = identity(observed)
                check(not result.get("timed_out"), "tool timed out")
                op.update(expected=row["feedback_id"], feedback=observed)
            if kind in ("SCORE", "VERIFY"):
                check(result["exit_code"] not in (124, 126, 127), "missing test dependency")
                row["passed"] = int(result["exit_code"] == 0)
                if rollout_shell(self.e.graph):
                    from evaluation.workloads.common.sampling.rollout import verdict
                    row["passed"] = int(verdict(result)["passed"])
            if kind == "VERIFY":
                row["guest_capabilities"] = await sample_guest(
                    self.b, self.sid, self.e.checks.memory_mib, self.e.checks.root(row)
                )
            if kind == "ARTIFACT":
                check(
                    not result["exit_code"] and not result["stdout_truncated"],
                    "incomplete solution digest",
                )
        self.path["ops"].append(op)
        self.end(row)
        return result

    async def exec(self, command, kind="TOOL"):
        return await self.operation(dict(kind=kind, command=command, timeout=900, stdin=""))

    async def save(self):
        row = self.event("SNAPSHOT", checkpoint_id=self.name)
        self.path["save"] = self.name
        if hasattr(self.e.probe, "before_save"):
            self.e.probe.before_save(self)
        record_prior_upper(self.b, self.sid, row)
        row["create_start_ns"] = time.monotonic_ns()
        snap = await self.b.snapshot(self.sid)
        row.update(snapshot_id=snap, create_ns=time.monotonic_ns() - row["create_start_ns"])
        self.e.handles[self.name] = snap
        self.e.saves[self.name] = row
        self.e.peak = max(self.e.peak, len(self.e.handles))
        row["post_seal_io"] = after_seal(self.b, self.sid)
        row["ram_layers"] = committed_layers(self.b, self.sid, snap)
        record_dax(self.b, self.sid, snap, row)
        timing = self.e.bundle(self.name).parent / "capture-timing.json"
        if timing.exists():
            data = json.loads(timing.read_bytes())
            row["timing"] = {k: v for k, v in data.items() if k.endswith(("_ns", "_bytes"))}
        self.end(row)

    async def retire(self):
        if self.e.probe:
            await self.e.probe.retire(self)
        row = self.event("RETIRE", sandbox_id=self.vm)
        if self.e.checks.needs_exit_check(row):
            row["exit_guest_capabilities"] = await sample_guest(
                self.b, self.sid, self.e.checks.memory_mib, self.e.checks.root(row)
            )
        tick = self.e.now()
        await self.b.delete(self.sid)
        row["exit_ns"] = self.e.now() - tick
        self.end(row)


class Engine:
    terminal_branch = None

    def __init__(
        self, backend, out, graph, *, run=None, wait="zero", reclaim=False, probe=None, switches=None,
    ):
        self.backend, self.out, self.graph = backend, Path(out), graph
        self.collect, self.wait, self.replay = run, wait, run is None
        self.runtime_reader = None
        source = graph.get("source", graph)
        if self.replay and functions.applies(source):
            self.runtime_reader = functions.load(self.out.parents[3], source)
        if self.replay and source.get("task") == "cython" and source.get("continued_from"):
            from evaluation.workloads.tasks.cython import display
            if display.applies(source):
                self.runtime_reader = display.load(self.out.parents[3], source)
        if self.replay and source.get("schedule") == flash.MAVEN_SCHEDULE and self.out.parent.parent.name == "replay":
            from evaluation.workloads.tasks.maven.jvm import load
            self.runtime_reader = load(self.out.parents[3], source)
        self.reclaim, self.probe = reclaim, probe
        self.switches = switches or {}
        if "clear_cache" in self.switches:
            from .vm.host_source import check_clear
            check(self.replay and not self.reclaim, "guest clearing requires standalone replay")
            check_clear(backend.session.target, self.switches, bpo=(
                graph.get("schedule") == flash.DESIGNED and graph["strategy"] == "rollout-bpo"))
        if self.switches.keys() & {"handoff_mode", "discard_handoff"}:
            check(self.replay and not self.reclaim, "handoff requires replay without cache advice")
            check_handoff(backend.session.target, self.switches)
        self.run_id = uuid.uuid4().hex
        self.handles, self.saves, self.rows = {}, {}, []
        self.peak = 0
        self.checks = GuestChecks(
            backend.vm_evidence,
            backend.capabilities,
            backend.session.target["memory_mib"],
            backend.session.profile["build_flavor"] == "upstream",
            vcpu=backend.session.target.get("replay_vcpus", graph["input"]["spec"]["vcpu"]),
            check_exits=True,
            expedited=getattr(backend.session, "target", {}).get("guest_expedited", False),
        )

    def bundle(self, label):
        return (
            self.backend.session.output
            / "service/snapshot-store/repository/snapshots"
            / self.handles[label]
            / "idax"
        )

    def residency(self, label, enable=False):
        if "dax" in self.saves[label]:
            return sealed(self.bundle(label), self.saves[label]["dax"]["capture"], enable)

    def now(self):
        return time.monotonic_ns() - self.origin

    async def wave(self, jobs):
        """A barrier encloses all launches, foreground operations, saves and owner exits."""
        wave = dict(paths=[], release=[])
        self.current = wave
        check(0 < len(jobs) <= self.graph["capacity"], "capacity")
        paths = []
        for name, parent, _ in jobs:
            path = dict(id=name, parent=parent, ops=[], save=None)
            wave["paths"].append(path)
            paths.append(PathRun(self, path))

        async def one(p, job):
            await p.start()
            await job(p)

        async with asyncio.TaskGroup() as group:
            for p, (_, _, job) in zip(paths, jobs):
                group.create_task(one(p, job))
        return paths

    async def close_wave(self, paths, saves=(), release=()):
        # An issued save can rotate its upper after a pruned sibling exits.
        # Keep all owners until the new upper identities have been verified.
        async with asyncio.TaskGroup() as group:
            for p in paths:
                if p.name in saves:
                    group.create_task(p.save())
        async with asyncio.TaskGroup() as group:
            for p in paths:
                group.create_task(p.retire())
        # No live VM can be using any of these sources across the wave barrier.
        check(not self.backend.live, "live reader at reclamation barrier")
        for label in saves:
            row = self.saves[label]
            row["post_exit_at_ns"] = self.now()
            row["ram_residency"] = ram_state(self.bundle(label).parents[2], row["ram_layers"])
            row["post_exit"] = self.residency(label, self.reclaim)
        # TVCache and earlier BPO cuts can outlive a wave with no new save.
        for label in self.handles:
            if label not in saves and label not in release:
                self.rows.append(
                    dict(
                        kind="RETAIN",
                        branch_id=label,
                        start_ns=self.now(),
                        post_exit=self.residency(label, self.reclaim),
                        end_ns=self.now(),
                    )
                )
        if hasattr(self.probe, "after_exit"):
            self.probe.after_exit([p.name for p in paths])
        for label in release:
            start = self.now()
            snapshot = self.handles[label]
            await self.backend.delete_snapshot(snapshot)
            del self.handles[label]
            self.rows.append(
                dict(
                    kind="RELEASE",
                    branch_id=label,
                    snapshot_id=snapshot,
                    start_ns=start,
                    end_ns=self.now(),
                )
            )
            self.current["release"].append(label)
        if not self.replay:
            self.graph["waves"].append(self.current)

    async def playback(self):
        check("record_type" not in self.graph, "cannot execute an upstream trajectory")
        validate(self.graph)
        graph = self.graph
        verdict = ["ARTIFACT", "VERIFY"]

        def stream(ops):
            async def play(path):
                for op in ops:
                    await path.operation(op)

            return play

        def after_scores(path):
            # An early or final PaTR submission still awaits all peers' scores.
            return path.get("decision") == "prune" or (
                graph["strategy"] in ("rollout-patr", "rollout-single") and path.get("decision") == "finish")

        for wave in graph["waves"]:
            if self.wait == "recorded":
                await asyncio.gather(
                    *(
                        asyncio.sleep(sum(t["ns"] for t in p.get("cached_turns", ())) / 1e9)
                        for p in wave["paths"]
                    )
                )
            jobs = []
            for p in wave["paths"]:
                ops = p["ops"]
                if after_scores(p):
                    check(
                        [o["kind"] for o in ops[-len(verdict):]] == verdict, "missing prune verdict"
                    )
                    ops = ops[:-len(verdict)]
                jobs.append((p["id"], p["parent"], stream(ops)))
            paths = await self.wave(jobs)
            # Pruning is decided only once the whole frontier has been scored.
            if hasattr(self.probe, "frontier"):
                self.probe.frontier(self, wave)
            async with asyncio.TaskGroup() as group:
                for path, p in zip(paths, wave["paths"]):
                    if after_scores(p):
                        group.create_task(stream(p["ops"][-len(verdict):])(path))
            await self.close_wave(paths, [p["id"] for p in wave["paths"] if p["save"]], wave["release"])

    async def run(self, work, plan):
        from host_density import MemoryCap

        # Read counters without entering a cap lease. The runtime owns the limit.
        counters = MemoryCap(self.backend.session.cgroup, 1)
        counters.initial, counters.before = counters.counters(), counters.events()
        self.origin = time.monotonic_ns()
        self.work = work
        try:
            # Cache keys and the trace digest belong to the recorded input.
            # A replay may change only the batch's explicitly requested vCPU/RAM pair.
            expected = self.graph["input"]
            target = self.backend.session.target
            if self.replay and "replay_guest_mib" in target:
                from evaluation.workloads.inputs import recorded_workload, workload
                check(expected == recorded_workload(self.graph), "unknown recorded input")
                expected = workload(self.graph["task"], memory_mib=target["replay_guest_mib"],
                                    vcpu=target["replay_vcpus"])
            check(expected == work, "different environment")
            if self.replay:
                await self.playback()
            else:
                await self.collect(self)
                self.graph["digest"] = graph_id(self.graph)
            depth = validate(self.graph)
            check(not self.handles and not self.backend.live, "unreleased resources")
            elapsed = self.now()
            if self.replay:
                audit_ram(self.rows, {v["sandbox_id"]: v for v in self.backend.vm_evidence}, waves=True,
                          terminal_branch=self.terminal_branch)
                validate_dax(self.rows, self.backend.session.profile["name"], fair=True)
            if not self.replay:
                name = "trajectory.json" if "record_type" in self.graph else "graph.json"
                with (self.out / name).open("xb") as stream:
                    stream.write(canonical(self.graph) + b"\n")
            return dict(
                status="PASS",
                run_id=self.run_id,
                elapsed_ns=elapsed,
                events=self.rows,
                graph_id=self.graph["digest"],
                depth=depth,
                peak_snapshots=self.peak,
                wait=self.wait,
                reclaim=self.reclaim,
                switches=self.switches,
                pressure=counters.counter_deltas(),
                cg_events=counters.events_delta(),
            )
        finally:
            try:
                if hasattr(self.probe, "close"):
                    await self.probe.close()
            finally:
                for sid in list(self.backend.live):
                    await self.backend.delete(sid)
                for snap in list(self.backend.snapshots):
                    await self.backend.delete_snapshot(snap)

    def failure_diagnostics(self):
        rollout = self.graph.get("strategy", "").startswith("rollout-")
        if rollout or 'host_source' in getattr(self.backend.session, 'target', {}):
            # Preserve both sides of any generation collision for offline auditing.
            (self.out / 'failed-events.json').write_bytes(canonical(self.rows))
        if rollout and not self.replay:
            current = getattr(self, "current", None)
            partial = dict(graph=self.graph, unfinished_wave=current if current not in self.graph["waves"] else None)
            (self.out / "partial.json").write_bytes(canonical(partial))
        return self.rows[-3:]
