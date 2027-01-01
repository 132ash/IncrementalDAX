"""Run one closed-loop batch. All services, VM handles and disposable paths are owned here."""
import asyncio
import os
import shutil
import time
import traceback
import uuid

from evaluation.setup.experiment import readiness
from evaluation.workloads.common.replay.asi import folder
from evaluation.workloads.common.sampling.release import idle
from evaluation.workloads.runner import evidence, ram_verify
from evaluation.workloads.runner.engine import Engine
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.vm.host_source import HANDOFF_MODES

from .inputs import ARMS, CAP, CPUS, GIB, MIX, capacity, images, reader_inputs, runtime
from host_density import MemoryCap

clock = time.monotonic_ns
write = runtime.write_json


async def dispatch(keys, n, execute, stagger=5):
    """One FIFO producer. Only the initial n admissions are staggered."""
    gate = asyncio.Semaphore(n)
    async def slot(index, key):
        try:
            await execute(index, key)
        finally:
            gate.release()

    async with asyncio.TaskGroup() as group:
        for i, key in enumerate(keys):
            if 0 < i < n:
                await asyncio.sleep(stagger)
            await gate.acquire()
            group.create_task(slot(i, key))


class Batch:
    def __init__(self, out, system, n, selected, session, smoke):
        self.out, self.session, self.selected = out, session, selected
        self.keys = MIX[:2] if smoke else MIX * 4
        self.backends, self.receipts = [], {}
        self.monitor = None
        self.record = dict(system=system, n=n, smoke=smoke, order=self.keys, run_id=uuid.uuid4().hex,
                           build_id=session.target["build_id"], host_cache_policy=session.target["host_cache_policy"],
                           runtime=str(session.output), slots=[], status="ERROR")
        mode, discard = HANDOFF_MODES["indexed"]
        self.switches = dict(handoff_mode=mode, discard_handoff=discard) if system == "I" else {}

    def bind(self):
        """Each backend needs the service URL allocated by ServiceSession.start()."""
        for i, key in enumerate(self.keys):
            graph = self.selected[key]
            root = self.out / f"{i+1:02}"
            dest = folder(root, graph["task"] + "-" + graph["strategy"], self.record["system"])
            dest.mkdir(parents=True)
            reader_inputs(root, graph)
            self.backends.append(runtime.CommandBackend(self.session, dest))

    async def one(self, index, key):
        backend = self.backends[index]
        backend.host_monitor = self.monitor
        graph = self.selected[key]
        engine = Engine(backend, backend.output, graph, switches=self.switches)
        slot = dict(key=key, run_id=engine.run_id, path=str(backend.output.relative_to(self.out)), start_ns=clock())
        self.record["slots"].append(slot)
        try:
            result = await backend.run_with_renewal(engine.run, graph["input"], dict(mode="campaign"))
            check(not backend.live and not backend.snapshots, "unreleased graph handle")
            self.receipts[index] = result
            slot["status"] = "PASS"
        except BaseException as error:
            slot.update(status="FAIL", error=repr(error))
            engine.failure_diagnostics()
            first = backend.output / "first-divergence.json"
            if first.exists():
                event = evidence.read(first)["event"]
                for response in evidence.rows(backend.output / "feedback.jsonl"):
                    if response["event"] == event and response["actual"].get("timed_out"):
                        slot["timeout"] = True
            raise
        finally:
            slot["end_ns"] = clock()
            print(self.out.name, index + 1, key, slot["status"], round((slot["end_ns"]-slot["start_ns"])/1e9, 2),
                  flush=True)

    async def play(self, cap):
        async def workload():
            self.record["rollout_start_monotonic_ns"] = clock()
            await dispatch(self.keys, self.record["n"], self.one)
        job = asyncio.create_task(runtime.within_disk_reserve(workload(), (self.out,), "mixed replay"))
        try:
            while not job.done():
                await asyncio.wait({job}, timeout=.25)
                if cap.events_delta()["oom_kill"]:
                    raise RuntimeError("cgroup OOM kill")
                if self.session.process.poll() is not None:
                    raise RuntimeError("service died")
            await job
        finally:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            self.record["end_ns"] = clock()

    async def measure(self, prepared):
        s, r = self.session, self.record
        installed = runtime.install_cache(prepared, s.output)
        installed.update(runtime.image_manifest(prepared, s.target), require_prepared=True)
        write(self.out / "prepared-cache.json", installed)
        r.update(prepared_cache_root=prepared["root"], prepared_cache_key=installed["cache_key"])
        s.start()
        self.bind()
        check(os.sched_getaffinity(s.process.pid) == set(CPUS), "service affinity changed")
        with MemoryCap(s.cgroup, CAP, disable_swap=True) as cap:
            r["limits"] = {key: int((s.cgroup / key).read_text()) for key in ("memory.max", "memory.swap.max")}
            check(r["limits"] == {"memory.max": CAP * GIB, "memory.swap.max": 0}, "wrong limits")
            cold = runtime.check_zero_residency(installed, s, r["run_id"], self.out, write)
            r.update(pre_run_backing_resident_bytes=cold["resident_bytes"], pre_run_backing_by_kind=cold["by_kind"])
            self.monitor = runtime.CgroupMonitor(s.binding, self.out / "monitor")
            try:
                await self.play(cap)
            finally:
                r.update(events=cap.events_delta(), pressure=cap.counter_deltas(),
                         peak_bytes=int((s.cgroup / "memory.peak").read_text()),
                         service_alive=s.process.poll() is None)
                r["monitor"] = self.monitor.stop()
        runtime.validate_installed(installed, s.output)
        runtime.validate_cache(prepared["root"], prepared["files"])
        r["status"] = "COMPLETE"

    def close(self):
        s, r = self.session, self.record
        cleanup = r["cleanup"] = s.close()
        cleanup["ublk"] = sorted({p for b in self.backends for p in runtime.ublk_cleanup(b)["ublk"]})
        cleanup["cgroup_removed"] = not s.cgroup or not s.cgroup.exists()
        cleanup["handles"] = sum(len(b.live) + len(b.snapshots) for b in self.backends)
        for i, result in self.receipts.items():
            b = self.backends[i]
            result.update(variant=ARMS[r["system"]], runtime=r["runtime"], backend=s.profile["name"],
                          build_id=r["build_id"], build_flavor=s.target["build_flavor"],
                          guest_capabilities=b.capabilities, ksm=b.ksm_states, sandbox_ids=b.sandbox_ids,
                          requested=dict(s.profile, allow_internet_access=False),
                          effective=dict(storage_mode=s.profile["storage_mode"], allow_internet_access=False,
                                         broker=all(vm["broker"] for vm in b.vm_evidence)),
                          evidence=dict(services=s.executables, vms=b.vm_evidence))
            write(b.output / "result.json", result)
        if (r.get("events") or {}).get("oom_kill"):
            r["status"] = "OOM"
        elif any(slot.get("timeout") for slot in r["slots"]):
            r["status"] = "TIMEOUT"
        evidence.clean(cleanup)
        check(cleanup["cgroup_removed"], "leaked service cgroup")
        if r["status"] == "COMPLETE":
            check(not cleanup["handles"], "live VM or snapshot after replay")
            if r["system"] != "A":
                saves = (e for i in sorted(self.receipts) for e in self.receipts[i]["events"]
                         if e["kind"] == "SNAPSHOT")
                proof = ram_verify.verify_layers(s.output / "service/snapshot-store/repository/managed-layers", saves)
                write(self.out / "ram-verified.json", proof)
        idle(s.output)
        for name in ("server.log", "service-cleanup.json", "service-identity.json"):
            if (s.output / name).is_file():
                shutil.copyfile(s.output / name, self.out / name)
        shutil.rmtree(s.output)
        cleanup["released"] = True


async def run(base, out, selected, system, n, smoke=False):
    free = capacity(base)
    target, profile, kernel, prep = await images(base, selected, system)
    out.mkdir()
    print("Admitting", out.name, "free GiB", round(free / GIB, 1), flush=True)
    with runtime.host_source.host_parameters(target, profile, runtime.ksm_lease) as before:
        write(out / "ready.json", dict(cpus=CPUS, node=0, free=free, ksm_before=before,
                                       samples=readiness.settle(base, 20)))
        root = base / "runtime" / profile["name"] / uuid.uuid4().hex[:16]
        root.mkdir(parents=True, mode=0o750)
        batch = Batch(out, system, n, selected, runtime.ServiceSession(target, profile, kernel, root), smoke)
        try:
            await batch.measure(prep)
        except Exception:
            batch.record["error"] = traceback.format_exc()
        finally:
            try:
                batch.close()
            except BaseException:
                batch.record["close_error"] = traceback.format_exc()
                raise
            finally:
                write(out / "batch.json", batch.record)
        if batch.record["status"] == "ERROR":
            raise RuntimeError(batch.record["error"][-2000:])
