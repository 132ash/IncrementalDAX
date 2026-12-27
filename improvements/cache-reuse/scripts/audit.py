"""Derive the C4/Ruff exploration tables from the retained private batches."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

from evaluation.checkpoint.pages import discard_counts
from evaluation.workloads.inputs import workload
from evaluation.workloads.portable import portable
from evaluation.workloads.runner import audit, metrics, ram_verify
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.vm.damon import GuestChecks
from evaluation.workloads.runner.vm.dax_evidence import validate_dax
from evaluation.workloads.runner.vm.ram import audit_ram

RELEASE = "c4-bpo-release"
FULL = "c4-bpo"
RUFF = "ruff-patr-long"
BUILD = "83b89b9a993dbbed6d71ffa387da8b0dfbfc765fa345efb36486eabffc2c8c33"
# T and W run on the C backend. An independent record on A supplies all reference outputs.
CASES = [
    ("c4a", FULL, "SC", 2, 768),
    ("release", RELEASE, "CS", 1, 4096), ("reverse", RELEASE, "SC", 1, 4096),
    ("diag", RELEASE, "S", 1, 4096), ("dispose", RELEASE, "T", 1, 4096),
    ("journal", RELEASE, "W", 1, 4096),
    ("pair1", RELEASE, "TS", 1, 4096), ("pair2", RELEASE, "ST", 1, 4096),
    ("full", FULL, "ST", 1, 4096), ("proof", RELEASE, "ST", 1, 4096),
    ("hot2", FULL, "TS", 1, 4096), ("demand", RELEASE, "M", 1, 4096),
    ("ruff", RUFF, "S", 2, 8192), ("ruff-t", RUFF, "T", 2, 8192),
    ("ruff-C", RUFF, "C", 2, 8192),
]


def read(path):
    return json.loads(path.read_bytes())


def clean(r):
    z = r["service_cleanup"]
    check(r["status"] == "PASS" and z["verified"] and z["credentials_removed"]
          and not any(v for k, v in z.items() if k not in ("verified", "credentials_removed")),
          "unfinished run or leaked resources")


def published(base):
    g = read_graph(base / "frozen" / (RELEASE + ".json"))
    folder = base / "reference" / "record" / RELEASE
    raw = read(folder / "graph.json")
    ref = read(folder / "result.json")
    clean(ref)
    check(portable(raw) == g and ref["variant"] == "A" and ref["graph_id"] == raw["digest"]
          and ref["input_digest"] == g["input"]["input_digest"]
          and g["digest"] == "32165cc091cf4166072d0e73eed1d18f0ba599d1f32b39bc5f5c1ff77061e64b",
          "different release capture")
    metrics.verify_events(g, ref)
    sizes = []
    for i, wave in enumerate(raw["waves"][:4]):
        row = wave["paths"][0]["ops"][0]["feedback"]["stdout"].split()
        block, count, train, valid = map(int, row[:4])
        check(block == i, "wrong release order")
        sizes.append((count, train, valid))
    check(sum(x[0] for x in sizes) == 9898 and sum(t + v for _, t, v in sizes) == 817461269,
          "missing C4 inputs")
    for p in raw["waves"][-1]["paths"]:
        n = int(p["parent"][3:]) + 1
        expected = sum(x[2] for x in sizes[:n])
        for op in (p["ops"][0], p["ops"][-1]):
            check(int(op["feedback"]["stdout"].split()[-1]) == expected, "wrong delivery size")
        if n == 4:
            check(int(p["ops"][-1]["feedback"]["stdout"].split()[0]) == 1042, "wrong validation split")
    return g, sizes


def validate(folder, g, arm, cpu, mib, cap):
    r = read(folder / "result.json")
    clean(r)
    spec = workload(g["task"], vcpu=cpu, memory_mib=mib)
    target = read(folder.parents[2] / "target.json")
    server = r["evidence"]["services"]["server"]["env"]
    daemon = r["evidence"]["services"]["uvm-ublk-daemon"]
    check(target["optimization_build"] == "standard-kvm-wake" and target["guest_expedited"]
          and target["ram_lower"] == daemon["ram_lower"] == "buffered"
          and target["host_source"] == server["IDAX_HOST_SOURCE"] == "off"
          and target["standard_prefault"] == server["IDAX_STANDARD_PREFAULT"] == "ahead"
          and target["restore_order"] == "longest" and not target["drop_host_caches"], "wrong runtime")
    flags = dict(handoff_mode="2", discard_handoff="Y" if arm == "T" else "N") if arm in "WT" else {}
    check(r["build_id"] == BUILD and r["variant"] == folder.name and r["switches"] == flags
          and r["graph_id"] == g["digest"] and r["input_digest"] == spec["input_digest"]
          and read(folder / "request.json")["workload"] == spec
          and r["memory_limits"] == {"memory.max": str(int(cap * metrics.G)), "memory.swap.max": "0"}
          and r["wait"] == "zero" and not r["reclaim"] and r["fair"] and r["durable_flush"] is True
          and r["prepared_cache_verified"] and r["pre_run_backing_resident_bytes"] == 0
          and r["guest_cache_policy"] == "natural" and r["monitor_profile"] == "light"
          and r["image"] == spec["spec"]["image"] and r["image_cache_reused"]
          and all(not r[field][k] for k in ("oom", "oom_kill") for field in ("memory_events", "cg_events")),
          "wrong cell")
    vms = r["evidence"]["vms"]
    check(len(vms) == sum(len(w["paths"]) for w in g["waves"])
          and {(v["vcpu"], v["memory_mib"]) for v in vms} == {(cpu, mib)}, "VM drift")
    metrics.verify_events(g, r)
    guest = GuestChecks(vms, r["guest_capabilities"], mib, False, check_exits=True, expedited=True, vcpu=cpu)
    for e in r["events"]:
        if e["kind"] not in ("RETAIN", "RELEASE"):
            guest.visit(e)
    check(guest.checked == {v["sandbox_id"] for v in vms}, "unchecked isolation")
    audit_ram(r["events"], {v["sandbox_id"]: v for v in vms}, waves=True)
    validate_dax(r["events"], r["backend"], fair=True)
    audit.check_policy(r, folder.name)
    # START runs the isolation check before applying the experimental switches.
    children = {e["branch_id"] for e in r["events"] if e["kind"] == "FORK"}
    check({s["branch"] for s in audit.readbacks(r)} == children, "missing restored guest readbacks")
    expected = flags or dict(handoff_mode="0", discard_handoff="N")
    for e in r["events"]:
        for key in ("guest_capabilities", "exit_guest_capabilities"):
            if key not in e:
                continue
            cache = e[key]["native_cache"]
            check(all(cache[k] == v for k, v in expected.items()), "unexpected handoff controls")
            if arm == "T":
                # Counters include ancestors. Never sum sibling observations.
                q = discard_counts(cache["discard_counts"])
                check(q["installed"] == q["acked"] and not q["failed"] and not q["busy"],
                      "incomplete targeted disposal")
    if arm == "T":
        check(any(e["dax"]["capture"]["installed_pages"] for e in r["events"]
                  if e["kind"] == "SNAPSHOT"), "no targeted work")
    ram_verify.validate_audit(r, read(folder / "ram-verified.json"))
    return r


def census(r, arm, batch, sizes):
    events = r["events"]
    restored = [(e["kind"], e["branch_id"], e["release_restored"]) for e in events if "release_restored" in e]
    digest = "9898 817461269 bfa54d6eecd7a3d2a4840eddffb58eedd979627f5c6e88b8a5c8b7cb306a9d7c"
    check(restored == ([("VERIFY", "r3m15", digest)] if batch == "proof" else []), "invalid whole-release check")
    samples = [e for e in events if "release_cache" in e]
    expected = [("FORK", f"r{i}m{limit}", f"cut{i}") for i in range(4) for limit in (15, 8)]
    check(sorted((e["kind"], e["branch_id"], e["parent_branch_id"]) for e in samples)
          == (expected if arm == "S" else []), "wrong census scope")
    for e in sorted(samples, key=lambda x: x["branch_id"]):
        name, rows = e["branch_id"], e["release_cache"]
        depth = int(name[1]) + 1
        check(len(rows) == depth * 2, "incomplete release")
        for k, x in enumerate(rows):
            i, kind = divmod(k, 2)
            check(x["kind"] == ("train", "valid")[kind] and x["block"] == i
                  and x["size"] == sizes[i][1 + kind] and x["pages"] == (x["size"] + 4095) // 4096
                  and 0 <= x["resident"] <= x["pages"], "bad file census")
            yield dict(batch=batch, branch=name, depth=depth, **x)


def timing(r, batch, graph, arm, cpu, mib, ordinal):
    m = metrics.metrics(r)
    events = r["events"]
    tools = [e for e in events if e["kind"] == "TOOL"]
    leaf = [e for e in tools if not e["branch_id"].startswith("cut")] if graph != RUFF else []
    saves = [e for e in events if e["kind"] == "SNAPSHOT"]
    installed = sum(e["dax"]["capture"]["installed_pages"] for e in saves)
    leaf_names = {e["branch_id"] for e in leaf}
    prefix = min(e["start_ns"] for e in events if e["kind"] == "FORK"
                 and e["branch_id"] in leaf_names) if leaf else None
    return dict(batch=batch, graph=graph, arm=arm, ordinal=ordinal, vcpu=cpu, guest_mib=mib,
                **{k: m[k] for k in ("cap_gib", "saves", "calls", "live", "passed", "ends", "cap_hits",
                                     "seconds", "peak_gib", "gib_s", "ram_mib", "create_ms", "read_mib")},
                tool_p95_ms=metrics.percentile([e["elapsed_ns"] for e in tools], .95) / 1e6,
                prefix_s=prefix / 1e9 if leaf else None,
                prefix_tool_s=sum(e["elapsed_ns"] for e in tools if e["branch_id"].startswith("cut")) / 1e9
                if leaf else None,
                delivery_ms=mean(e["elapsed_ns"] for e in leaf) / 1e6 if leaf else None,
                delivery_root_mib=sum(metrics.blocks(e, "read") for e in leaf) / metrics.M if leaf else None,
                installed=installed, incremental=sum(e["dax"]["capture"]["incremental_installed_pages"]
                                                     for e in saves),
                input_digest=r["input_digest"], graph_digest=m["graph"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("batch", "previous", "out"):
        parser.add_argument(key, type=Path)
    a = parser.parse_args()
    release, sizes = published(a.batch)
    runs, resident, by_root = [], [], []
    for sub, label, arms, cpu, mib in CASES:
        graph = release if label == RELEASE else read_graph(GRAPHS / (label + ".json"))
        for index, arm in enumerate(arms, 1):
            backend = "C" if arm in "WT" else arm
            directory = (a.previous if sub == "ruff-C" else a.batch) / sub / "replay" / label / backend
            if sub == "ruff-C":
                table = Path(__file__).resolve().parents[2] / "agent-rollout/results/tables/receipts.csv"
                with table.open() as f:
                    row, = (v for v in csv.DictReader(f) if v["graph"] == label and v["arm"] == arm)
                check(sha256((directory / "result.json").read_bytes()).hexdigest() == row["result_sha256"],
                      "wrong historical receipt")
            r = validate(directory, graph, arm, cpu, mib, 30.5 if label == RUFF else 12)
            if sub in ("diag", "proof"):
                resident.extend(census(r, arm, sub, sizes))
            else:
                runs.append(timing(r, sub, label, arm, cpu, mib, index))
                if label == RELEASE:
                    saves = [e for e in r["events"] if e["kind"] == "SNAPSHOT"]
                    for i, (cut, e) in enumerate(zip(metrics.cuts(r), saves, strict=True)):
                        check(cut["branch"] == f"cut{i}", "wrong cut order")
                        # One view of the live chain after its owner exits. Do not sum across roots.
                        sources = metrics.sources(e)
                        check(len({s["digest"] for s in e["ram_layers"]}) == len(e["ram_residency"]) == i + 1
                              and len({tuple(s["identity"]) for s in sources}) == len(sources) == i + 1
                              and not e["post_exit"]["enabled"], "duplicate layer or cache advice")
                        ram_pages = sum(x["resident"] for x in e["ram_residency"])
                        leaves = [e for e in r["events"] if e["kind"] == "TOOL"
                                  and e["branch_id"] in (f"r{i}m8", f"r{i}m15")]
                        check(len(leaves) == 2, "missing delivery")
                        by_root.append(dict(batch=sub, arm=arm, root=cut["branch"],
                                            train_bytes=sum(t for _, t, _ in sizes[:i+1]),
                                            valid_bytes=sum(v for _, _, v in sizes[:i+1]),
                                            save_ms=cut["create_ms"], ram_mib=cut["ram_bytes"] / metrics.M,
                                            ram_chain_resident_mib=ram_pages / 256,
                                            sealed_chain_resident_mib=cut["source_before_pages"] / 256,
                                            delivery_ms=mean(e["elapsed_ns"] for e in leaves) / 1e6,
                                            root_read_mib=sum(metrics.blocks(e, "read") for e in leaves) / metrics.M))
    a.out.mkdir(parents=True, exist_ok=False)
    metrics.dump(a.out / "runs.csv", runs)
    metrics.dump(a.out / "resident.csv", resident)
    metrics.dump(a.out / "roots.csv", by_root)


if __name__ == "__main__":
    main()
