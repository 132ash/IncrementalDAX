"""Same-file, zero-wait small comparisons. Separate prepared images per arm and round."""
from collections import defaultdict
from pathlib import Path
import shutil
import subprocess
import sys
import time

from evaluation.workloads.runner.backends import TUNING, RAM_BUILDS
from . import after, report, run
from .verify import (ORDERS, check, check_path, check_policy, common, diag, graph_id, load, paired,
                     sha, verify_events, workload, audit_ram)

UPSTREAM = "002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b"
CASES = (*ORDERS, "write", "random")


def validate_screen(root, name="seq"):
    cell = root / name
    lock = load(cell / "lock.json")
    choice = "sequential" if name == "seq" else name.removesuffix("-buffered")
    if choice.endswith("-expedited"):
        check(lock.get("guest_expedited") is True, "missing expedited RCU")
        choice = choice.removesuffix("-expedited")
    check(lock["install"] == "standard-kvm-" + choice
          and lock["candidate"] == ("ahead" if choice in ("ahead", "combined", *TUNING) else "fastlookup")
          and (cell / "verified.json").is_file() and not (cell / "runtime").exists(), "no screen")
    tables = defaultdict(list)
    report.diagnostic_cell(cell, "off", lock, tables)
    check(all(not row["external_private"] and not row["lost"] for row in tables["ioctls"]), "ioctl trace")
    for key in ("gate", "ept1"):
        folder = cell / "files" / key
        after.readback(cell, folder, lock)
        if choice in ("report", "combined", *TUNING):
            counts = [e["exit_guest_capabilities"]["checkpoint_counts"]
                      for e in load(folder / "result.json")["events"] if "exit_guest_capabilities" in e]
            check(counts and any(c[0] for c in counts) and not any(c[3] for c in counts), "guest reporting")
    if name.endswith("-buffered"):
        sample = load(cell / "lower.json")
        check(sample["status"] == "MATCH" and sample["root_io_engine"] == 2 and sample["ram_io_engine"] == 0
              and sample["buffered_ro_fds"] > 0, "RAM lower startup")
    check(load(cell / "files/ept1/held.read")["bounds"]["complete"], "missing boundaries")
    for row in tables["diagnostics"]:
        if row["order"] == "shuffle":
            check(not any(row[k] for k in ("single_resolve", "already_present", "short_skipped",
                                           "advice_target", "completed_pages")), "shortcut on jump")
        if row["order"] == "pread" and row["side"] == "R":
            check(row["completed_pages"] and row["single_resolve"] + row["already_present"] > 0,
                  "no sequential shortcut")
    return tables


def cases(arm):
    return CASES if arm != "O" else ("pread", "shuffle")


def config(root, baseline):
    stock = after.stock(root, baseline)
    new = after.candidate(stock, "sequential")
    old = after.candidate(stock, "restore-both")
    a = run.host_build.ROOT / "build/fair/upstream/build-manifest.json"
    m = run.host_build.manifest.load_manifest(a, "upstream", verify=True)
    check(m["build_id"] == UPSTREAM, "AgentENV drift")
    return dict(A=dict(build=UPSTREAM, fixture=stock["fixture"], boot=stock["boot"],
                       artifacts={k: v["sha256"] for k,v in m["artifacts"].items()}), O=old, C=new)


def audit(cell, arm, n, label, lock):
    upstream = arm == "A"
    folder = cell / "files" / label
    result = load(folder / "result.json")
    graph = load(folder / "graph.json")
    expected = workload("django")
    check(graph["digest"] == graph_id(graph) == result["graph_id"] and graph["phase"] == "time-" + label
          and graph["inputs"]["fixture"] == lock["fixture"] and "file_rq.ko" not in graph["inputs"]
          and result["input_digest"] == expected["input_digest"]
          and result["image"]["digest"] == expected["spec"]["image"]["digest"], "wrong file inputs")
    check_path(result["events"], graph)
    verify_events(graph, result)
    check_policy(result, "A" if upstream else "C")
    audit_ram(result["events"], {v["sandbox_id"]:v for v in result["evidence"]["vms"]})
    ef = result["effective"]
    check(result["build_id"] == lock["build"] and result["status"] == "PASS"
          and result["service_cleanup"]["verified"] and not result["service_cleanup"]["forced_stop"]
          and not result["switches"] and result["prepared_cache_verified"]
          and Path(result["runtime"]).is_relative_to(cell / "runtime")
          and Path(result["prepared_cache_root"]).is_relative_to(cell / "prepared-caches")
          and result["memory_limits"] == {"memory.max": str(61 << 29), "memory.swap.max": "0"}
          and result["wait"] == "zero" and not result["reclaim"] and not result["memory_events"]["oom"]
          and not result["memory_events"]["oom_kill"] and not result["pre_run_backing_resident_bytes"]
          and not result["observer_elapsed_ns"] and result["guest_cache_policy"] == "natural"
          and all(ef[k] for k in ("upper_direct_io", "lower_direct_io", "body_direct_io", "damon"))
          and not ef["ksm"] and ef["durable_flush"] == ("unknown" if upstream else True)
          and all(v["vcpu"] == 2 and v["memory_mib"] == 8192 for v in result["evidence"]["vms"]),
          "changed environment")
    if upstream:
        check(result["backend"] == "agentenv-upstream" and ef["vmm_cache"] == "Unsafe", "wrong upstream")
    else:
        common(folder, result, lock, "off")
        after.readback(cell, folder, lock)
        if lock["install"] in RAM_BUILDS:
            daemon = result["evidence"]["services"]["uvm-ublk-daemon"]
            mode = lock.get("ram_lower", "direct")
            check(daemon["root_io_engine"] == 2 and daemon["ram_lower"] == mode
                  and daemon["ram_io_engine"] == (2 if mode == "direct" else 0), "wrong RAM IO")
    info = load(folder / "actions.json")["info"]
    early = load(folder / "timing.json")
    op = {"write": "4k", "random": "random"}.get(label, "page")
    write = info["writer"]["write"]
    check(write["bytes"] == (4096 if op == "page" else 2 << 20)
          and write["calls"] * 4096 == write["bytes"] and write["fsync_ns"] > 0, "different write")
    for name, obj in info.items():
        check(obj["state"]["ram"] == ("base" if name == "base" else "page")
              and (upstream or obj["state"]["flags"]["count_writes"] == "N"), "RAM or instrumentation")
    for side in ("left", "right"):
        obj = info[side]
        read = obj["read"]
        check(read["hashes"] == graph["hashes"]["tiny/" + op]["hashes"]
              and 0 < read["first_ns"] <= read["elapsed_ns"] <= read["total_ns"]
              and bool(read["map_ns"]) == (label == "mmap")
              and early[side] == {k:v for k,v in obj.items() if k != "state"}, "wrong file data")
        if not upstream:
            check(obj["after"] == list(range(1024)) and (side != "right" or obj["before"] == list(range(1024))),
                  "missing source pages")
    meta = dict(arm=arm, case=label, round=n, graph=graph["digest"])
    timing = dict(meta, **{"write_" + k: write[k] for k in ("bytes", "io_ns", "fsync_ns", "total_ns")},
                  **{side+"_"+k:info[side]["read"][k] for side in ("left","right")
                     for k in ("first_ns","elapsed_ns","total_ns")}, result=sha(folder/"result.json"),
                  cpu_us=result["host_total_cpu"]["usage_usec"], peak_B=result["memory_peak_bytes"],
                  read_B=result["io_delta"].get("rbytes",0), write_B=result["io_delta"].get("wbytes",0))
    return timing, result


def release(cell, arm):
    target = load(cell / "target.json")
    check(cell.resolve() == cell and target["runtime_root"] == str(cell/"runtime")
          and target["image_cache_root"] == str(cell/"prepared-caches")
          and (target.get("host_source") == "off" if arm != "A" else "host_source" not in target),
          "foreign paths")
    prep = load(cell / "preparation-cleanup.json")
    check(not any(prep[k] for k in ("errors","processes","mounts","ublk")), "preparation cleanup")
    paired.assert_idle(cell)
    for name in ("runtime", "prepared-caches"):
        p = cell / name
        check(p.resolve() == p and p.is_dir(), "wrong cleanup tree")
        shutil.rmtree(p)


def stage(root, cell, key, *args):
    with (root / "meta" / (cell.name + "-" + key + ".log")).open("xb") as log:
        print(time.strftime("%T"), cell.name, key, flush=True)
        subprocess.run([*run.PIN, paired.RUN, args[0], cell, *args[1:]], stdout=log, stderr=-2, check=True)


def prepare(root, name, arm, lock, task="django"):
    cell = root / name
    mode = "A" if arm == "A" else "C"
    check(cell.parent == root and not cell.exists() and shutil.disk_usage(root).free > 60 << 30, "batch path")
    options = [] if arm == "A" else run.options(lock, "O")
    subprocess.run([paired.RUN, "init", cell, *options], check=True)
    shutil.copy2(root/"lock/fixture", cell/"fixture")
    stage(root, cell, "prepare", "prepare", mode, task)
    backend = "agentenv-upstream" if arm == "A" else "idax-full"
    prep, = [p for p in (cell/"prepared-caches"/backend).iterdir() if p.is_dir()]
    after.preparation_cost(cell, prep, lock)
    for f in ("preparation-cleanup.json",) if arm == "A" else ("preparation-cleanup.json","flush-audits.json","host-source.jsonl"):
        shutil.copy2(prep/f, cell/f)
    if arm != "A":
        diag.audit_preparation(cell, lock["boot"], lock["build"])
        paired.check_vms(cell, "off", 1)
    return cell


def schedule(n):
    check(n in (1,2,3), "unexpected round")
    arms = "OCA" if n == 2 else "ACO"
    for label in CASES:
        for arm in arms:
            if label in cases(arm):
                yield arm, label


def series(root, baseline, n):
    validate_screen(root)
    locks = config(root, baseline)
    check(locks["C"]["build"] == load(root / "seq/lock.json")["build"], "wrong candidate")
    note = root / "parity.json"
    if not note.exists():
        with note.open("xb") as f:
            f.write(run.canonical(locks))
    check(locks == load(note), "lock drift")
    cells = {}
    for arm, label in schedule(n):
        lock = locks[arm]
        if arm not in cells:
            cells[arm] = prepare(root, f"sample-{arm}-{n}", arm, lock)
        cell = cells[arm]
        stage(root, cell, label, "file-io", "time-"+label, "A" if arm == "A" else "C", label)
        row, result = audit(cell, arm, n, label, lock)
        print(arm, label, *(round(row[k]/1e6, 3) for k in ("left_elapsed_ns", "right_elapsed_ns", "write_total_ns")),
              [(e["kind"], round(e.get("create_ns", e["elapsed_ns"])/1e6, 2))
               for e in result["events"] if e["kind"] in ("SNAPSHOT","FORK")], flush=True)
        if label == cases(arm)[-1]:
            release(cell, arm)
    check(locks == config(root, baseline), "input drift")


if __name__ == "__main__":
    series(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
