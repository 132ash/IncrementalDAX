"""One diagnostic replay on the stock LVM host. Never use this for cost runs."""
import argparse
from importlib import import_module
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from uuid import uuid4

from evaluation.AgentSandboxBench.scripts.host_sandbox_monitor import _pressure_us, identity
from evaluation.workloads.runner.backends import BRANCH_VARIANTS
from evaluation.workloads.runner.policy import AGENT_CAPS, EXPLORE_CAPS

CAPS = EXPLORE_CAPS | AGENT_CAPS

cold_disk = import_module("improvements.standard-kvm.tests.cold_disk")
RUN = Path(__file__).resolve().parents[3] / "evaluation/run.sh"
CGROUP = Path("/sys/fs/cgroup")
DISK = Path("/sys/block/sdb")


def check_batch(batch, graph, arm):
    if batch.is_relative_to(RUN.parents[1]):
        raise ValueError("use a private batch outside the repository")
    target = json.loads((batch / "target.json").read_bytes())
    output = batch / "replay" / graph / arm
    if output.exists() or output.resolve() != output:
        raise ValueError("diagnosis requires a fresh replay directory")
    device = batch.stat().st_dev
    seed = batch
    if "repeat_of" in target:
        seed = Path(target["repeat_of"])
        if seed != seed.resolve(strict=True) or seed.is_relative_to(RUN.parents[1]):
            raise ValueError("expected private preparation batch")
        original = json.loads((seed / "target.json").read_bytes())
        if "repeat_of" in original or target != dict(original, repeat_of=str(seed),
                                                   runtime_root=str(batch / "runtime")):
            raise ValueError("changed repeat policy")
    for key, root in (("runtime_root", batch / "runtime"), ("image_cache_root", seed / "prepared-caches")):
        folder = root / BRANCH_VARIANTS[arm]
        if Path(target[key]) != root or folder.resolve() != folder:
            raise ValueError("storage must belong to this batch")
        if any(p.exists() and p.stat().st_dev != device for p in (root, folder)):
            raise ValueError("batch and storage must use the same disk")
    volume = Path("/sys/dev/block") / f"{os.major(device)}:{os.minor(device)}"
    if (sorted(p.name for p in (volume / "slaves").iterdir()) != ["sdb3"]
            or tuple(map(int, (DISK / "dev").read_text().split(":"))) != cold_disk.DISK):
        raise ValueError("expected the stock LVM backing disk")
    return output


def sample(runtime, service):
    """Only inspect threads in the newly launched service's verified cgroup."""
    group = Path(service["cgroup"])
    if group.parent != CGROUP or not re.fullmatch(r"asb-eval-[0-9a-f]{32}", group.name):
        raise ValueError("unexpected service cgroup")
    info = group.stat()
    pid = service["pid"]
    members = (group / "cgroup.procs").read_text().split()
    if type(pid) != int or pid <= 0:
        raise ValueError("invalid service PID")
    if str(pid) not in members:
        return None  # service shutdown
    if ([info.st_dev, info.st_ino] != service["cgroup_identity"]
            or identity(pid) != service["identity"]
            or not Path(f"/proc/{pid}/fd/1").samefile(runtime / "server.log")):
        raise ValueError("service ownership changed")
    blocked = []
    for member in members:
        for task in Path("/proc", member, "task").glob("*"):
            try:
                if (task / "stat").read_text().rsplit(") ", 1)[1][0] != "D":
                    continue
                if f"0::/{group.name}" not in (task / "cgroup").read_text().splitlines():
                    continue
                stack = re.findall(r"\] (\w+)\+", (task / "stack").read_text())
                blocked.append([(task / "comm").read_text().strip(), stack[:24]])
            except (FileNotFoundError, ProcessLookupError):
                continue  # worker exited
    now = time.monotonic_ns()
    psi = _pressure_us(group)
    if not group.exists():
        return None
    pressure = [[psi[k][state] for state in ("some", "full")] for k in ("io", "cpu")]
    memory = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    stats = [int(memory[k]) for k in ("pgmajfault", "pgscan", "file_dirty", "file_writeback")]
    return [now, *pressure, list(map(int, (DISK / "stat").read_text().split())), stats, blocked]


def replay(batch, graph, arm, samples):
    root = batch / "runtime" / BRANCH_VARIANTS[arm]
    previous = set(root.glob("*/service-identity.json"))
    command = [RUN, "replay", batch, graph, arm, "--wait", "zero", "--cap", str(CAPS[graph])]
    if arm == "C":
        command += ["--handoff", "indexed"]
    runtime = None
    with subprocess.Popen(command) as job:
        while job.poll() is None:
            if runtime is None:
                found = set(root.glob("*/service-identity.json")) - previous
                if found:
                    receipt, = found
                    if receipt.resolve() != receipt:
                        raise ValueError("unexpected service path")
                    service = json.loads(receipt.read_bytes())
                    runtime = receipt.parent
            if runtime is not None:
                try:
                    row = sample(runtime, service)
                except (FileNotFoundError, ProcessLookupError):
                    row = None  # service or cgroup retired
                if row:
                    samples.append(row)
            time.sleep(.04)  # observer only
    if job.returncode:
        raise RuntimeError(f"replay failed with status {job.returncode}")
    return runtime


def write(path, value):
    with open(path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        json.dump(value, stream)


def diagnose(batch, graph, arm):
    output = check_batch(batch, graph, arm)
    trace = Path("/sys/kernel/tracing/instances") / ("tail-" + uuid4().hex)
    samples = []
    try:
        trace.mkdir()
        try:
            (trace / "tracing_on").write_text("0")
            (trace / "trace_clock").write_text("mono")
            (trace / "buffer_size_kb").write_text("8192")
            major, minor = cold_disk.DISK
            for op in ("insert", "issue", "complete"):
                event = trace / "events/block" / ("block_rq_" + op)
                (event / "filter").write_text(f'dev == {(major << 20) + minor} && rwbs ~ "R*"')
                (event / "enable").write_text("1")
            (trace / "tracing_on").write_text("1")
            try:
                runtime = replay(batch, graph, arm, samples)
            finally:
                (trace / "tracing_on").write_text("0")
            raw = (trace / "trace").read_text()
        finally:
            trace.rmdir()
        result = json.loads((output / "result.json").read_bytes())
        if result["status"] != "PASS" or runtime != Path(result["runtime"]) or len(samples) < 2:
            raise ValueError("missing samples or mismatched replay")
        rows = cold_disk.trace_rows(raw, result["rollout_start_monotonic_ns"])
        if not rows[2]:
            raise ValueError("no completed reads")
        write(output / "disk.json", rows)
        print(graph, arm, len(samples), rows[:2])
    except BaseException as exc:
        error = output / "probe-error.json" if output.is_dir() else batch / f"{graph}-{arm}-probe-error.json"
        write(error, dict(error=repr(exc), samples=len(samples)))
        raise
    finally:
        if samples and output.is_dir():
            write(output / "diagnose.json", samples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("graph", choices=CAPS)
    parser.add_argument("arm", choices=("S", "C"))
    args = parser.parse_args()
    # Let the replay driver finish its own cleanup before removing the trace.
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    diagnose(args.batch.resolve(strict=True), args.graph, args.arm)
