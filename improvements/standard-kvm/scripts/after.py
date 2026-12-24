"""Run the bare-metal stock host cells. Timing is separate from the traced probes."""
from collections import defaultdict
from pathlib import Path
import shutil
import sys

from evaluation.workloads.runner.backends import AHEAD_BUILD, COMBINED_BUILD, FAST_BUILD, FAST_MODES, REPORT_BUILD, SEQUENTIAL_BUILD, SPARSE_BUILD

from . import report, run
from .run import canonical, check, host_build, load, paired, sha
from .verify import GRAPHS_K, ORDERS, PREFIX, location

ARCHIVED_PLANS = {
    "improvements/standard-kvm/PLAN.md",
    "improvements/standard-kvm/BOOT.md",
    "improvements/standard-kvm/OPTIMIZATION.md",
}


# K recorded these sources for retired host tools. Verify the originals
# against K's immutable lock without making them part of a new run's source list.
RETIRED_ASB = {f"evaluation/AgentSandboxBench/scripts/{name}.py" for name in (
    "experiment_memory", "fast_cache_metadata", "host_backing_charge_scope",
    "host_backing_evidence", "host_backing_pfn_batch", "host_backing_pfn_live",
    "host_backing_pfn_plan", "host_backing_pfns", "host_deleted_backing",
    "host_existing_cache_owner", "host_file_page_charge", "host_file_pfn_query",
    "host_ram_capture", "host_rollout_shared", "host_rootfs_layers",
    "host_schedule_cache_layers", "host_schedule_files", "host_special_metadata",
    "isolated_storage", "kernel_cache_metadata", "monitor_profiles", "ram_page_evidence",
    "snapshot_cache_residency", "vmm_page_evidence",
)}


def current_path(name):
    if name == "improvements/unpatched-host/scripts/paired.py":
        return str(Path(paired.__file__).relative_to(paired.REPO))
    if name == "improvements/unpatched-host/scripts/trace.py":
        return str(run.TRACE.relative_to(paired.REPO))
    if name.startswith("evaluation/file_io/"):
        return "evaluation/checkpoint/files/" + name.removeprefix("evaluation/file_io/")
    return name


def schedule(stage):
    check(stage in ("initial", "final"), "unknown schedule")
    for n in range(1, 2 if stage == "initial" else 4):
        groups = "B" if stage == "initial" else ("BO" if n % 2 else "OB")
        for label in (*ORDERS, *GRAPHS_K[::1 if n % 2 else -1]):
            for group in groups:
                yield [f"{stage}-{group}-{label.split('-')[0]}-{n}", group, label, n]


def stock_inputs(baseline, paths, original):
    """Validate old identities against the active files, including the moved C fixture."""
    digests = {}
    for name in sorted(paths):
        path = paired.REPO / name
        if name in ARCHIVED_PLANS and not path.exists() and not path.is_symlink():
            path = baseline / "locked-inputs" / name
        digests[name] = sha(path)
    for name, digest in original.items():
        if name in RETIRED_ASB:
            check(sha(baseline / "locked-inputs" / name) == digest, "archived source drift: " + name)
        elif name.startswith(("evaluation/workloads/graphs/", "moti/")) or name.endswith((".md", "fixture.c")):
            check(digests[current_path(name)] == digest, "input drift: " + name)
    return digests


def stock(root, baseline):
    check(root.is_absolute() and root.resolve() == root and root.stat().st_mode & 0o777 == 0o700, "batch")
    k = baseline / "lock-zero.json"
    check(sha(k) == "7615eb474903dc07884159c82c7b11b8a151a58a35a3c0b675beec6a77a9f761", "K inputs")
    old, probe = load(k), load(root / "host.json")
    lock = paired.config()
    check(lock["boot"] == probe["boot"] != old["boot"] and lock["release"] == probe["kernel"] == "6.19.9+"
          and probe["probe_errno"] == 25 and probe["api"] == 12 and probe["prefault"] and probe["readonly"]
          and probe["ept"] == "Y" and probe["ublk"] and {"cpu", "memory", "io"} <= set(probe["controllers"]),
          "stock boot or capabilities")
    for key in ("artifacts", "build", "cpus", "numa", "governors", "ksm", "thp", "mount"):
        check(lock[key] == old[key], "different from K: " + key)
    lock.pop("schedule")
    # The old runner keys are immutable receipt identifiers. Hash the
    # corresponding live modules at their published locations on new runs.
    paths = {current_path(name) for name in old["scripts"] if name not in RETIRED_ASB}
    paths.update(lock["scripts"])
    # paired.config already tracks checkpoint/files recursively.
    paths.update(str(p.relative_to(paired.REPO)) for p in (paired.RUN.parent / "setup").glob("*.py"))
    paths.update(str(p.relative_to(paired.REPO)) for p in Path(__file__).parent.glob("*.py"))
    lock["scripts"] = stock_inputs(baseline, paths, old["scripts"])
    lock.update(fixture=sha(root / "lock/fixture"), wait="zero", module=sha(root / "lock/file_rq.ko"))
    check(lock["fixture"] == old["fixture"] and lock["module"] == sha(baseline / "lock/file_rq.ko"),
          "different file fixture")
    return lock


def diagnostics(root, lock):
    tables = defaultdict(list)
    cell = root / "B-diag"
    report.diagnostic_cell(cell, "off", lock, tables, ept="ept2" if (cell / "files/ept2").exists() else "ept1")
    print("B", [(r["order"], r["phase"], r["ept_pages"]) for r in tables["diagnostics"] if r["side"] == "R"],
          flush=True)
    if (cell / "runtime").exists():
        paired.cleanup(cell)


def candidate(lock, choice):
    from evaluation.workloads.runner.backends import TUNING, TUNING_COMPONENTS
    if choice in ("handoff-expedited-buffered", "wake-expedited-buffered"):
        return dict(candidate(lock, choice.replace("-expedited", "")), guest_expedited=True)
    if choice.endswith("-buffered") and choice.removesuffix("-buffered") in (
            "sparse", "ahead", "report", "combined", *TUNING):
        return dict(candidate(lock, choice.removesuffix("-buffered")), ram_lower="buffered")
    if choice in TUNING:
        prev = candidate(lock, "combined")
        build = "standard-kvm-" + choice
        stage = host_build.ROOT / "build" / build / "integrated"
        manifest = host_build.manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        original = load(stage.parents[1] / COMBINED_BUILD / "integrated/build-manifest.json")
        flags = dict(original["standard_kvm"], build=build, combined_build_id=prev["build"],
                     **dict.fromkeys(TUNING[choice], True))
        module = sha(stage / "file_rq.ko")
        if any(TUNING_COMPONENTS[k] == "kernel" for k in TUNING[choice]):
            flags["file_rq_sha256"] = module
        artifacts = {k: v["sha256"] for k,v in manifest["artifacts"].items()}
        check(manifest["standard_kvm"] == flags and manifest["parent_build_id"] == lock["build"]
              and module == flags["file_rq_sha256"]
              and artifacts.keys() == prev["artifacts"].keys()
              and {k for k in artifacts if artifacts[k] != prev["artifacts"][k]}
              == {TUNING_COMPONENTS[k] for k in TUNING[choice]}, "wrong tuning variant")
        return dict(prev, install=build, build=manifest["build_id"], artifacts=artifacts, module=module)
    variants = {"sparse": (SPARSE_BUILD, "sequential"), "ahead": (AHEAD_BUILD, "sparse"),
                "report": (REPORT_BUILD, "sparse"), "combined": (COMBINED_BUILD, "report")}
    if choice in variants:
        build, parent = variants[choice]
        prev = candidate(lock, parent)
        stage = host_build.ROOT / "build" / build / "integrated"
        m = host_build.manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        spec = m["standard_kvm"]
        artifacts = {k: v["sha256"] for k, v in m["artifacts"].items()}
        if choice == "combined":
            ahead = candidate(lock, "ahead")
            check(spec["ahead_build_id"] == ahead["build"] and spec["report"] and spec["ahead"]
                  and artifacts["firecracker"] != ahead["artifacts"]["firecracker"], "merged VMM")
        probe = sha(stage / "file_rq.ko")
        changed = {"kernel"} if choice == "report" else {"firecracker"}
        check(spec["build"] == build and spec[choice] is True and spec["sequential"] is True
              and m["parent_build_id"] == lock["build"] and spec[parent + "_build_id"] == prev["build"]
              and spec["restore_order"] == "longest" and spec["fast_path"] is True
              and spec["file_rq_sha256"] == probe and (choice == "report" or probe == prev["module"])
              and artifacts.keys() == prev["artifacts"].keys()
              and {k for k in artifacts if artifacts[k] != prev["artifacts"][k]} == changed,
              "wrong derivative")
        return dict(prev, install=build, build=m["build_id"], artifacts=artifacts, module=probe,
                    candidate="ahead" if choice in ("ahead", "combined") else "fastlookup")
    if choice == "sequential":
        prev = candidate(lock, "fast-fastlookup")
        stage = host_build.ROOT / "build" / SEQUENTIAL_BUILD / "integrated"
        m = host_build.manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        spec = m["standard_kvm"]
        artifacts = {k: v["sha256"] for k, v in m["artifacts"].items()}
        check(spec["build"] == SEQUENTIAL_BUILD and spec["sequential"] is True
              and m["parent_build_id"] == lock["build"] and spec["fast_build_id"] == prev["build"]
              and spec["restore_order"] == "longest" and spec["fast_path"] is True
              and spec["file_rq_sha256"] == sha(stage / "file_rq.ko") == prev["module"]
              and artifacts.keys() == prev["artifacts"].keys()
              and {k for k in artifacts if artifacts[k] != prev["artifacts"][k]} == {"kernel"},
              "wrong sequential candidate")
        return dict(prev, install=SEQUENTIAL_BUILD, build=m["build_id"], artifacts=artifacts)
    fast = choice.startswith("fast-")
    cold = choice in ("file", "near")
    restore = cold or fast or choice.startswith("restore-")
    if fast:
        choice = choice.removeprefix("fast-")
        check(choice in FAST_MODES, "unknown fast mode")
        build = FAST_BUILD
    elif restore:
        choice = choice.removeprefix("restore-")
        check(cold or choice in ("read", "mmap", "both"), "restore mode")
        build = "standard-kvm-cold" if cold else "standard-kvm-restore"
    else:
        check(choice in ("off", "hints", "read", "mmap", "both"), "candidate mode")
        build = "standard-kvm-vmm" if choice == "hints" else "standard-kvm"
    stage = host_build.ROOT / "build" / build / "integrated"
    m = host_build.manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
    artifacts = {k: v["sha256"] for k, v in m["artifacts"].items()}
    changed = {k for k in lock["artifacts"] if lock["artifacts"][k] != artifacts[k]}
    check(m["parent_build_id"] == lock["build"] and m["standard_kvm"]["build"] == build
          and m["standard_kvm"]["file_rq_sha256"] == sha(stage / "file_rq.ko")
          and set(artifacts) == set(lock["artifacts"])
          and changed == ({"firecracker"} if choice == "hints" else {"firecracker", "kernel"}),
          "candidate identity")
    check(m["standard_kvm"].get("restore_order") == ("longest" if restore else None), "restore order")
    if fast:
        parent = candidate(lock, "restore-both")
        check(m["standard_kvm"]["fast_path"] is True
              and m["standard_kvm"]["restore_build_id"] == parent["build"]
              and {k for k, v in artifacts.items() if parent["artifacts"][k] != v}
              == {"kernel", "firecracker"}, "wrong fast candidate")
    elif restore:
        parent = candidate(lock, "restore-both" if cold else choice)
        key = "restore_build_id" if cold else "standard_build_id"
        check(m["standard_kvm"][key] == parent["build"]
              and artifacts["kernel"] == parent["artifacts"]["kernel"]
              and parent["module"] == sha(stage / "file_rq.ko"), "changed restore guest")
    return dict(lock, order="longest" if restore else None, build=m["build_id"], artifacts=artifacts, module=sha(stage / "file_rq.ko"),
                candidate=choice, parent=lock["build"], install=build)


def readback(cell, folder, lock):
    target = load(cell / "target.json")
    check(target.get("guest_expedited") == lock.get("guest_expedited"), "guest RCU policy")
    check(target.get("ram_lower") == lock.get("ram_lower"), "RAM lower policy")
    check(target.get("restore_order") == lock.get("order"), "target restore order")
    check(target["host_source"] == "off" and target.get("standard_prefault") == lock.get("candidate")
          and target["optimization_build"] == lock.get("install", "unpatched-host"), "wrong deployment")
    from evaluation.workloads.runner.backends import DERIVATIVES
    for path in (cell, folder):
        for row in report.jsonlines(path / "host-source.jsonl"):
            if "base" in DERIVATIVES.get(lock.get("install"), ()):
                check((row["stats"]["base_normal"], row["stats"]["base_failed"]) == (1, 0),
                      "base readback")
            check(row.get("restore_order") == lock.get("order"), "VMM restore order")
            check(row.get("standard_prefault") == lock.get("candidate") and not row["source_hints"]
                  and not any(row["stats"]["private"]), "source policy")
    if (folder / "graph.json").exists():
        inputs = load(folder / "graph.json")["inputs"]
        check(inputs["fixture"] == lock["fixture"] and inputs.get("file_rq.ko", lock["module"]) == lock["module"],
              "fixture or module drift")


def preparation_cost(cell, prep, lock):
    """Keep the cost of the initial conversion separate from cache installation."""
    if lock.get("install") not in ("standard-kvm-handoff", "standard-kvm-wake"):
        return
    info = load(prep / "prepared.json")
    check(info["spec"]["build_id"] == lock["build"] and Path(info["root"]) == prep, "wrong preparation")
    rows = load(prep / "native-cache/catalog.json")
    stats = []
    for row in rows:
        wb = row.get("layer_writeback")
        if lock["install"] == "standard-kvm-wake":
            check(wb and wb["layers"] == len(row["key"]["files"]) - 1
                  and 0 <= wb["submitted"] <= wb["layers"] and wb["ns"] >= 0, "writeback receipt")
            stats.append(wb)
        else:
            check(wb is None, "unexpected early layer writeback")
    check(rows and info["image_prewarm_elapsed_ns"] > 0, "missing preparation cost")
    with (cell / "conversion.json").open("xb") as stream:
        stream.write(canonical(dict(elapsed_ns=info["image_prewarm_elapsed_ns"], writeback=stats)))


def screen(root, baseline, name, choice, *, gate=True, held=True):
    from subprocess import run as invoke
    import time
    lock = candidate(stock(root, baseline), choice)
    cell = root / name
    check(cell.parent == root and not cell.exists() and shutil.disk_usage(root).free > 60 << 30, "screen path")
    invoke([paired.RUN, "init", cell, *run.options(lock, "O")], check=True)
    (cell / "lock.json").write_bytes(canonical(lock))
    shutil.copy2(root / "lock/fixture", cell / "fixture")

    def traced(label, stage, *args):
        print(time.strftime("%F %T"), name, label, flush=True)
        with (root / "meta" / (name + "-" + label + ".log")).open("xb") as log:
            invoke([*run.PIN, "/usr/bin/python3", "-B", run.TRACE, cell / (label + "-trace.json"),
                    paired.RUN, stage, cell, *args], stdout=log, stderr=-2, check=True)

    traced("prepare", "prepare", "C", "django")
    prep, = [p for p in (cell / "prepared-caches/idax-full").iterdir() if p.is_dir()]
    preparation_cost(cell, prep, lock)
    for f in ("preparation-cleanup.json", "flush-audits.json", "host-source.jsonl"):
        shutil.copy2(prep / f, cell / f)
    report.diagnostic_cell(cell, "off", lock, defaultdict(list), gate=False, ept=False)
    if gate:
        traced("gate", "file-io", "gate", "C", "gate")
        report.diagnostic_cell(cell, "off", lock, defaultdict(list), ept=False)
        readback(cell, cell / "files/gate", lock)
    traced("ept1", "file-io", "ept-held" if held else "ept", "C", "ept1")
    tables = defaultdict(list)
    report.diagnostic_cell(cell, "off", lock, tables, gate=gate, held=held)
    readback(cell, cell / "files/ept1", lock)
    check(lock == candidate(stock(root, baseline), choice), "candidate changed")
    paired.cleanup(cell)
    print(name, [(r["order"], r["phase"], r["ept_pages"], r["standard"], r["mmio_exits"],
                  r.get("completed_pages")) for r in tables["diagnostics"] if r["side"] == "R"], flush=True)
    (cell / "verified.json").write_bytes(canonical(tables))


def prefix(root, baseline, name, choice, label):
    check(label in PREFIX and (root / name).parent == root, "diagnostic prefix")
    group = "B" if choice == "B" else "O"

    def config():
        base = stock(root, baseline)
        return base if group == "B" else candidate(base, choice)

    lock = config()
    job = [name, group, label, 1]
    path = root / (name + ".json")
    with path.open("xb") as out:
        out.write(canonical(dict(job=job, lock=lock)))
    run.execute(root, [job], lambda _: lock, lambda: config() == lock)
    tables = defaultdict(list)
    report.unit(root, lock, tables, job, 0)
    readback(root / name, location(root / name, label), lock)
    for row in tables["restore"]:
        print(row["branch"], row["fork_ns"], row["prefault_ns"])
    for row in tables["readers"]:
        print(row["left"], row["right"], row["source"], row["both"], row["shared"])


def freeze(root, baseline, mode, cell):
    base = stock(root, baseline)
    locked = candidate(base, mode)
    prev = load(cell / "lock.json")
    check(all(locked[k] == prev[k] for k in ("boot", "build", "module", "candidate", "artifacts", "parent")),
          "different screening candidate")
    check((cell / "verified.json").exists() and not (cell / "runtime").exists(), "not verified")
    tables = defaultdict(list)
    report.diagnostic_cell(cell, "off", locked, tables)
    check(load(cell / "files/ept1/held.read")["bounds"]["complete"], "no alias or EOF test")
    for label in ("gate", "ept1"):
        readback(cell, cell / "files" / label, locked)
    check(all(not item["lost"] and not item["external_private"] for item in tables["ioctls"]), "ioctl audit")
    from .evidence import nested
    nested(root, locked, defaultdict(list))
    return dict(B=base, O=locked, jobs=list(schedule("final")), screen=cell.name)


def series(root, baseline, stage, *args):
    base = stock(root, baseline)
    diagnostics(root, base)
    if stage == "initial":
        record = dict(B=base, jobs=list(schedule(stage)))
    elif stage == "final":
        mode, name = args
        record = freeze(root, baseline, mode, root / name)
    else:
        raise ValueError("unknown series")
    path = root / (stage + ".json")
    if not path.exists():
        with path.open("xb") as out:
            out.write(canonical(record))
    check(record == load(path), "changed lock")

    def unchanged():
        return (stock(root, baseline) == base and
                (stage == "initial" or candidate(base, mode) == record["O"]))

    run.execute(root, record["jobs"], lambda group: record[group], unchanged)


if __name__ == "__main__":
    root, baseline = Path(sys.argv[1]), Path(sys.argv[2])
    if sys.argv[3] == "prefix":
        prefix(root, baseline, *sys.argv[4:])
    elif sys.argv[3] == "screen":
        screen(root, baseline, *sys.argv[4:6], gate="--short" not in sys.argv, held="--short" not in sys.argv)
    else:
        series(root, baseline, *sys.argv[3:])
