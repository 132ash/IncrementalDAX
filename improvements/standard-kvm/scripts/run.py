"""Serial K0, K and first-wave diagnostic. Never reuse a prepared image or a running cell."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from evaluation.setup import host_build
from evaluation.workloads.runner.events import canonical, check
from .verify import ORDERS, PREFIX, desc, diag, load, paired, qualify, schedule, sha

PIN = ["numactl", "--physcpubind=" + ",".join(map(str, paired.CPUS)), "--membind=0"]
TRACE = Path(paired.__file__).with_name("trace.py")


def config(root):
    lock = paired.config()
    parent = host_build.manifest.load_manifest(
        host_build.next_build.BUILD / "integrated/build-manifest.json", "integrated", verify=True)
    build = load(host_build.BUILD / "integrated/build-manifest.json")
    check(lock["release"] == "6.19.9-idax-asb-host" and load(root / "host.json")["boot"] == lock["boot"]
          and build["parent_build_id"] == parent["build_id"] and build["optimization_inputs"] == host_build.inputs()
          and {k for k, h in lock["artifacts"].items() if h != parent["artifacts"][k]["sha256"]} == {"firecracker"},
          "host or build drift")
    lock.update(schedule=list(schedule()), parent=parent["build_id"], fixture=sha(root / "lock/fixture"),
                wait="zero")
    files = list((paired.REPO / "evaluation/file_io").glob("*.py"))
    files.extend([paired.REPO / "evaluation/file_io/fixture.c", TRACE, Path(__file__),
                  Path(__file__).with_name("verify.py")])
    files.extend(Path(__file__).resolve().parents[1].glob("*.md"))
    from evaluation.workloads.xarray import SOURCE
    files.extend([SOURCE / "task.json", SOURCE / "rollouts.json", SOURCE / "guest-runner.sh"])
    files.extend(SOURCE.glob("segments/*/actions.tsv"))
    lock["scripts"].update({str(f.relative_to(paired.REPO)): sha(f) for f in files})
    return lock


def pressure():
    return {s: Path("/proc/pressure", s).read_text() for s in ("cpu", "memory", "io")}


def run(root):
    check(root.is_absolute() and root.resolve() == root and root.stat().st_mode & 0o777 == 0o700, "batch")
    lock = config(root)
    frozen = root / "lock-zero.json"
    if frozen.exists():
        check(load(frozen) == lock, "lock changed")
    else:
        with frozen.open("xb") as out:
            out.write(canonical(lock))
    execute(root, lock["schedule"], lambda group: lock, lambda: config(root) == lock)


def options(lock, group):
    from evaluation.workloads.runner.backends import DERIVATIVES
    if group == "O":
        if lock.get("install") in ("standard-kvm-sequential", "standard-kvm-sparse", "standard-kvm-ahead", "standard-kvm-report", "standard-kvm-combined", *DERIVATIVES):
            flag = "--standard-" + lock["install"].removeprefix("standard-kvm-")
            if lock.get("guest_expedited"):
                return [flag, lock["ram_lower"], "--guest-expedited"]
            return [flag, lock["ram_lower"]] if "ram_lower" in lock else [flag]
        if lock.get("install") == "standard-kvm-fast":
            return ["--standard-fast", lock["candidate"]]
        if lock.get("install") == "standard-kvm-cold":
            return ["--standard-cold", lock["candidate"]]
        return ["--standard-restore" if lock.get("order") else "--standard-kvm", lock["candidate"]]
    return ["--host-source", "on" if group == "K" else "off"]


def execute(root, jobs, select_lock, unchanged, *, fork_trace=False):
    for name, group, label, number in jobs:
        check(not fork_trace or label == "ruff-bpo", "only Ruff requires all restore waves")
        lock = select_lock(group)
        cell = root / name
        if cell.exists():
            check((cell / "end.json").is_file() and not (cell / "runtime").exists()
                  and not (cell / "prepared-caches").exists(), "incomplete cell " + name)
            qualify(cell, group, label, lock, fork_trace=fork_trace)
            continue
        mode = "on" if group == "K" else "off"
        task = "django" if label in ORDERS else desc(label)["task"]
        check(unchanged() and shutil.disk_usage(root).free > 60 << 30, "inputs or disk")
        check(not list(Path("/sys/kernel/tracing/instances").glob("h0-*")), "active trace")
        print(time.strftime("%F %T"), "start", name, flush=True)
        env = dict(boot=lock["boot"], loadavg=os.getloadavg(), pressure=pressure(),
                   free=shutil.disk_usage(root).free, start_ns=time.monotonic_ns())
        policy = options(lock, group)
        subprocess.run([paired.RUN, "init", cell, *policy], check=True)
        (cell / "start.json").write_bytes(canonical(env))

        def stage(action, *args):
            size = ["--large"] if label == "ruff-first" and action == "replay" else []
            trace = (["/usr/bin/python3", "-B", TRACE, *size, cell / (action + "-trace.json")]
                     if label in PREFIX else [])
            with (root / "meta" / (name + "-" + action + ".log")).open("xb") as log:
                subprocess.run([*PIN, *trace, paired.RUN, action, cell, *args],
                               stdout=log, stderr=subprocess.STDOUT, check=True)

        if label in ORDERS:
            shutil.copy2(root / "lock/fixture", cell / "fixture")
        stage("prepare", "C", task)
        prep, = [p for p in (cell / "prepared-caches/idax-full").iterdir() if p.is_dir()]
        for f in ("preparation-cleanup.json", "flush-audits.json", "host-source.jsonl"):
            shutil.copy2(prep / f, cell / f)
        diag.audit_preparation(cell, lock["boot"], lock["build"])
        paired.check_vms(cell, mode, 1)
        env["prepared_ns"] = time.monotonic_ns()
        (cell / "prepared.json").write_bytes(canonical(env))
        if label in ORDERS:
            stage("file-io", "time-" + label, "C", label)
        else:
            trace = "--trace-readers" if label == "readers" else "--trace-fork"
            flags = [trace, "--first-wave"] if label in PREFIX else (["--trace-fork"] if fork_trace else [])
            stage("replay", task + "-bpo", "C", "--wait", lock["wait"],
                  "--cap", "30.5", *flags)
        env.update(finish_ns=time.monotonic_ns(), final_load=os.getloadavg(), final_pressure=pressure())
        (cell / "finished.json").write_bytes(canonical(env))
        result, m, _, _ = qualify(cell, group, label, lock, fork_trace=fork_trace)
        check(unchanged(), "input drift during run")
        paired.cleanup(cell)
        env.update(released_ns=time.monotonic_ns(), free_after=shutil.disk_usage(root).free)
        (cell / "end.json").write_bytes(canonical(env))
        print(time.strftime("%F %T"), "verified", name, result["status"], m["seconds"], flush=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]))
