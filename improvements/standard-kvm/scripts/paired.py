"""Run fixed alternating C pairs in separate, disposable batches. Stop on failed validation."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.metrics import metrics, verify_events
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.vm.host_source import validate
from evaluation.workloads.runner.vm.dax_evidence import validate_dax
from evaluation.setup.host_build import BUILD, ROOT, manifest

REPO = ROOT.parent
RUN = REPO / "evaluation/run.sh"
CPUS = list(range(8, 56, 2))
GRAPHS = {"django-patr": "4", "ruff-bpo": "30.5"}


def config():
    m = manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)
    scripts = [RUN, Path(__file__).resolve()]
    for tree in ("workloads", "checkpoint", "AgentSandboxBench/scripts"):
        scripts.extend(p for p in (RUN.parent / tree).rglob("*.py") if ".artifacts" not in p.parts)
    scripts.extend((RUN.parent / "workloads/graphs").glob("*.json"))
    scripts.extend([ROOT / "scripts/configure.py", ROOT / "scripts/build_manifest.py"])
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    release = os.uname().release
    governors = {Path(f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_governor").read_text().strip() for i in CPUS}
    return dict(boot=boot, release=release, config=sha256(Path("/boot/config-" + release).read_bytes()).hexdigest(),
                cpus=CPUS, numa=0, governors=sorted(governors), build=m["build_id"],
                artifacts={k: v["sha256"] for k, v in m["artifacts"].items()},
                scripts={str(p.relative_to(REPO)): sha256(p.read_bytes()).hexdigest() for p in sorted(scripts)},
                thp=Path("/sys/kernel/mm/transparent_hugepage/enabled").read_text().strip(),
                ksm=Path("/sys/kernel/mm/ksm/run").read_text().strip(),
                mount=subprocess.check_output(["findmnt", "-no", "SOURCE,FSTYPE,OPTIONS", "-T", "/data"], text=True).strip(),
                schedule=[[i, graph, mode, cap] for i in range(1, 7) for graph, cap in GRAPHS.items()
                          for mode in (("on", "off") if i % 2 else ("off", "on"))])


def load(path):
    return json.loads(path.read_bytes())


def check_vms(folder, mode, count):
    ready, exits = {}, {}
    for line in (folder / "host-source.jsonl").read_bytes().splitlines():
        row = json.loads(line)
        check(row["mode"] == mode and row["stage"] in ("ready", "exit"), "policy or stage")
        validate(mode, row["cold"], row)
        receipt = ready if row["stage"] == "ready" else exits
        check(row["pid"] not in receipt and row["ksm"]["ksm_mergeable"] == "no", "duplicate or KSM")
        receipt[row["pid"]] = row
    check(ready.keys() == exits.keys() and len(ready) == count, "incomplete VMM readback")
    for pid, row in exits.items():
        check(row["stats"]["restore"] == ready[pid]["stats"]["restore"], "restore changed")
    return exits


def validate_cell(cell, graph, mode, cap, lock):
    folder = cell / "replay" / graph / "C"
    result = load(folder / "result.json")
    verify_events(load(REPO / f"evaluation/workloads/graphs/{graph}.json"), result)
    m = metrics(result)
    check(m["build"] == lock["build"] and m["wait"] == "recorded" and not m["reclaim"]
          and m["cap_gib"] == float(cap) and m["durable_flush"] is True and not result["switches"]
          and result["memory_limits"]["memory.swap.max"] == "0"
          and result["memory_events"]["oom"] == 0 and not result.get("source_trace") and not (folder / "source-trace").exists()
          and result["service_cleanup"]["verified"], "cell qualification")
    check_policy(result, "C")
    flags = list(readbacks(result))
    check(flags and all(f["demand_batch"] == "Y" for f in flags), "demand batching")
    for event in result["events"]:
        if event["kind"] in ("SNAPSHOT", "FORK"):
            check("upper_versions" in event, "no writable inode generations")
        if event["kind"] == "SNAPSHOT":
            check("prior_upper_versions" in event, "missing pre-seal generation")
    m["reuse"] = validate_dax(result["events"], result["backend"], fair=True)["upper_inode_reuse"]
    validate_audit(result, load(folder / "ram-verified.json"))
    vms = result["evidence"]["vms"]
    check(all(v["vcpu"] == 2 and v["memory_mib"] == 8192 for v in vms), "guest size")
    samples = check_vms(folder, mode, len(vms))
    check(set(samples) == {v["pid"] for v in vms}, "VMM identities")
    check(mode == "off" or sum(x["stats"]["private"][4] for x in samples.values()) > 0, "no hints")
    return m


def assert_idle(cell):
    prefix = str(cell) + "/"
    check(not any(prefix in line for line in Path("/proc/self/mountinfo").read_text().splitlines()), "mount")
    for p in Path("/proc").glob("[0-9]*"):
        try:
            for fd in [p / "cwd", *(p / "fd").iterdir()]:
                try:
                    check(not os.readlink(fd).startswith(prefix), "open batch file")
                except FileNotFoundError:
                    continue
            check(prefix not in (p / "maps").read_text(errors="replace"), "active mapping")
        except (FileNotFoundError, ProcessLookupError):
            continue


def cleanup(cell):
    check(cell.resolve() == cell and (cell / "target.json").is_file(), "foreign batch")
    target = load(cell / "target.json")
    check(target["runtime_root"] == str(cell / "runtime")
          and target["image_cache_root"] == str(cell / "prepared-caches")
          and target.get("host_source") in ("on", "off"), "unrelated experiment")
    prep = load(cell / "preparation-cleanup.json")
    check(not any(prep[k] for k in ("errors", "processes", "mounts", "ublk")), "preparation cleanup")
    assert_idle(cell)
    for name in ("runtime", "prepared-caches"):
        path = cell / name
        check(path.resolve() == path, "foreign cleanup tree")
        shutil.rmtree(path)


def run(root):
    lock = config()
    if root.exists():
        check(load(root / "lock.json") == lock, "batch inputs changed")
    else:
        root.mkdir(mode=0o750)
        (root / "lock.json").write_bytes(canonical(lock))
    for i, graph, mode, cap in lock["schedule"]:
        start = time.monotonic_ns()
        cell = root / f"{i}-{graph}-{mode}"
        check(config() == lock, "host or inputs changed")
        check(not list(Path("/sys/kernel/tracing/instances").glob("h0-*")), "diagnostic ioctl tracing active")
        if cell.exists():
            # Only a qualified, stopped run may be resumed after offline validation failed.
            m = validate_cell(cell, graph, mode, cap, lock)
            if not (cell / "end.json").exists():
                cleanup(cell)
                env = load(cell / "start.json")
                env.update(released_ns=time.monotonic_ns(), resumed=True)
                (cell / "end.json").write_bytes(canonical(env))
            print("verified existing", cell.name, m["seconds"], flush=True)
            continue
        check(shutil.disk_usage(root).free > 60 << 30, "insufficient free disk space")
        print(time.strftime("%F %T"), cell.name, flush=True)
        subprocess.run([RUN, "init", cell, "--host-source", mode], check=True)
        env = dict(loadavg=os.getloadavg(), start_ns=start, boot=lock["boot"])
        (cell / "start.json").write_bytes(canonical(env))
        cmd = ["numactl", "--physcpubind=" + ",".join(map(str, CPUS)), "--membind=0", RUN]
        subprocess.run([*cmd, "prepare", cell, "C", graph.split("-")[0]], check=True)
        prep, = [p for p in (cell / "prepared-caches/idax-full").iterdir() if p.is_dir()]
        check_vms(prep, mode, 1)
        for f in ("preparation-cleanup.json", "host-source.jsonl", "flush-audits.json"):
            shutil.copy2(prep / f, cell / f)
        env["prepared_ns"] = time.monotonic_ns()
        subprocess.run([*cmd, "replay", cell, graph, "C", "--wait", "recorded", "--cap", cap], check=True)
        env.update(finish_ns=time.monotonic_ns(), final_load=os.getloadavg())
        m = validate_cell(cell, graph, mode, cap, lock)
        check(config() == lock, "host or inputs changed during replay")
        cleanup(cell)
        env["released_ns"] = time.monotonic_ns()
        (cell / "end.json").write_bytes(canonical(env))
        print("verified", m["seconds"], m["cpu_s"], m["peak_gib"], "reuse", m["reuse"], flush=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve())
