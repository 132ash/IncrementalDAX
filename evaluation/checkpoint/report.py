"""Verify private opt19-next receipts and regenerate anonymous evidence tables."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.workloads.runner import metrics
from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.checkpoint.measurements import curve, cuts, feedback_sha256
from evaluation.workloads.runner.events import check, number
from evaluation.workloads.runner.vm.dax_evidence import validate_dax
from evaluation.workloads.runner.vm.ram import audit_ram

from . import io_probe
from .pages import COUNTERS, RECORD, _decode, discard_counts
from .run import BACKGROUND, CAPS, LABELS, ORIGINAL, PATHS, controls, fragment
from .timeline import JOURNAL, guest_io, memory_rows, timeline, unique

COSTS = ("seconds peak_gib avg_gib gib_s cpu_s read_mib write_mib guest_root_read_mib "
         "guest_root_write_mib ram_mib create_ms max_ms exit_ms freeze_ms handoff_ms "
         "report_free_ms ram_scan_ms ram_export_ms ram_publish_ms writeback_mib "
         "first_p50_ms first_p95_ms restore_ms tools_s").split()


def check_path(events, graph):
    saves, releases = unique(events, "SNAPSHOT"), unique(events, "RELEASE")
    forks, exits = unique(events, "FORK"), unique(events, "RETIRE")
    paths = [p for w in graph["waves"] for p in w["paths"]]
    check(tuple(saves) == tuple(p["id"] for p in paths if p["save"])
          and saves.keys() == releases.keys() and exits.keys() == {p["id"] for p in paths}
          and forks.keys() == {p["id"] for p in paths if p["parent"]}, "changed branches")
    for branch, save in saves.items():
        check(save["end_ns"] <= exits[branch]["start_ns"]
              and save["snapshot_id"] == releases[branch]["snapshot_id"], "invalid save")
    for p in paths:
        b, parent = p["id"], p["parent"]
        if parent:
            f = forks[b]
            check(parent == f["parent_branch_id"] and f["snapshot_id"] == saves[parent]["snapshot_id"]
                  and exits[parent]["end_ns"] <= f["start_ns"] < exits[b]["start_ns"],
                  "parent still alive or unexpected fork")
        waits = [e for e in events if e["kind"] == "WAIT" and e["branch_id"] == b]
        for e, goal in zip(waits, (x["ns"] for x in p["ops"] if x["kind"] == "WAIT"), strict=True):
            check(e["end_ns"] - e["start_ns"] >= goal - 1_000_000, "missing recorded wait")
    check(max(e["end_ns"] for e in exits.values()) <= min(e["start_ns"] for e in releases.values()),
          "early release")


def counter_delta(stats, prev):
    row = {k: stats[k] if k in ("peak_held", "held", "samples") else stats[k] - prev.get(k, 0)
           for k in COUNTERS}
    check(min(row.values()) >= 0 and not any(row[k] for k in ("held", "bad_sentinel", "lost"))
          and row["installed"] <= row["removed"] and row["peak_held"] <= 1025
          and row["verified"] == row["sentinels"]
          and row["acked"] + row["failed"] == row["sent"] == row["eligible"]
          and row["timeouts"] <= row["failed"] and row["eligible"] + row["busy"] <= row["installed"],
          "inconsistent target counts or leaked reference")
    return row


def guest_counters(events, flags, app, arm):
    for e in events:
        g = e.get("exit_guest_capabilities") or e.get("guest_capabilities") or {}
        if not g.get("native_cache"):
            continue
        b, cache = e["branch_id"], g["native_cache"]
        expected = flags.copy()
        if arm == "fault" and b != "audit":
            expected.update(discard_timeout="N", discard_reuse="Y")
        check(all(cache.get(k) == v for k, v in expected.items()) and cache["count_writes"] == "N",
              "guest switch mismatch")
        mode, *nums = cache["handoff_counts"].split()
        check(mode == flags["handoff_mode"], "guest mode differs")
        handoff = dict(zip(JOURNAL, map(int, nums), strict=True))
        if "handoff_cost" in cache:
            handoff.update(zip(("pre_freeze_completed", "register_ns", "invalidate_ns"),
                               map(int, cache["handoff_cost"].split()), strict=True))
        stat = discard_counts(cache["discard_counts"])
        counter_delta(stat, {})
        yield dict(branch=b, event=e["kind"], mode=mode, chain_end=b == PATHS[app][1][0],
                   **{k: cache[k] for k in expected},
                   **handoff, **{"discard_" + k: v for k, v in stat.items()})


def samples(folder, result, save, prev):
    branch = save["branch_id"]
    item = result["next_samples"][branch]
    raw = (folder / (branch + ".bin")).read_bytes()
    check(sha256(raw).hexdigest() == item["digest"], "guest sample digest mismatch")
    d = counter_delta(item["stats"], prev)
    stride, pages = int(result["switches"]["discard_sample"]), item["pages"]
    check(d["installed"] == save["dax"]["capture"]["installed_pages"]
          and d["samples"] == len(pages) == (d["removed"] + stride - 1) // stride
          and len(raw) == len(pages) * RECORD.size, "wrong target denominator")
    decoded, _ = _decode(raw, stride)
    for p, record in zip(pages, decoded, strict=True):
        check(all(p[k] == v for k, v in record.items()), "changed guest sample")
        check(p["source_match"] is not False and p["sentinel_ok"] is not False
              and (not p["acked"] or p["ram_discarded"])
              and (not p["reused"] or p["sentinel_ok"]), "unverified page handoff or reuse")
    if stride == 1:
        for k in ("removed", "installed", "eligible", "sent", "acked", "verified"):
            check(sum(x[k] for x in pages) == d[k], "guest sample differs from counters")
    subset = [p for p in pages if p["installed"]]
    if result["treatment"] == "fault":
        if branch == "g0r2":
            check(d["timeouts"] == d["sent"] > 0 and not d["acked"], "timeout not exercised")
        else:
            check(d["verified"] == 1, "reuse not exercised")
    row = dict(branch=branch, stride=stride, sample_sha256=item["digest"], **d,
               sampled_installed=len(subset), sampled_acked=sum(x["acked"] for x in subset),
               wb_hint=sum(x["writeback_hint"] for x in subset),
               before_freeze=sum(x["before_sync"] for x in subset),
               source_match=sum(x["source_match"] is True for x in subset),
               sector_match=sum(x["sector_match"] is True for x in subset),
               discarded_marker=sum(bool(x["ram_discarded"]) for x in subset),
               parent_payload=sum(x["ram_parent"] == "payload" for x in subset),
               payload=sum(x["ram_record"] == "payload" for x in subset),
               explicit_zero=sum(x["ram_record"] == "zero" for x in subset),
               hole=sum(x["ram_record"] == "hole" for x in subset),
               same=sum(x["ram_target_bytes"] == 4096 for x in subset),
               ambiguous=sum(x["ram_target_bytes"] is None for x in subset),
               target_bytes=sum(x["ram_target_bytes"] or 0 for x in subset),
               acked_zero=sum(x["acked"] and x["ram_record"] == "zero" for x in subset),
               acked_same=sum(x["acked"] and x["ram_target_bytes"] == 4096 for x in subset),
               changed=sum(x["ram_content"] == "other" for x in subset))
    # Counters and sample ordinal suffice for public reproduction of denominators.
    # Keep all physical identifiers, inode names and page hashes private.
    fields = ("ordinal installed eligible sent acked reused verified error writeback_hint before_sync "
              "source_match sector_match ram_discarded ram_parent ram_parent_content ram_record "
              "ram_content ram_export_bytes ram_target_bytes sampled_location_count sentinel_ok").split()
    checks = result["versions"]
    if "blocks" in item:
        for state in io_probe.BLOCK_PHASES:
            row["block_" + state] = sum(p["block_phase"] == state for p in subset)
    selected = item.get("checked_ordinals", [])
    check(len(set(selected)) == len(selected) <= item.get("selected", 0)
          and set(selected) <= {p["ordinal"] for p in subset}, "invalid restored sample")
    row.update(audit_selected=item.get("selected"), audit_validated=len(selected) if "selected" in item else None)
    rows = []
    for p in pages:
        readers = [b for b in ("g2r0", "g2r1") if branch == "g1r2"
                   and [p["ino"], p["igen"], p["original_sha256"], p["original_sha256"]]
                   in checks.get(b + "_pages", []) and p["index"] == 0]
        if p["ordinal"] in selected:
            readers.append("audit")
        rows.append(dict(branch=branch, **{k: p[k] for k in fields},
                         block_phase=p.get("block_phase"), checked_readers=" ".join(readers)))
    row["checked_pages_both"] = sum(x["checked_readers"] == "g2r0 g2r1" for x in rows)
    return row, rows


def sum_if(rows, name, scale=1):
    if rows and all(r.get(name) is not None for r in rows):
        return sum(r[name] for r in rows) / scale


def preserve_mounts(root):
    """Keep the exact root-mount line before retiring private runtime trees."""
    for path in sorted(root.glob("*/*/*/result.json")):
        if path.parts[-4] not in ("cost", "diagnostic"):
            continue
        r = json.loads(path.read_bytes())
        runtime = Path(r["runtime"])
        check(runtime.parent == root / "runtime" / r["backend"] and r["service_cleanup"]["verified"],
              "unverified serial log")
        lines = []
        for log in (runtime / "service/logs/serial").glob("*/firecracker-stdout.log"):
            raw = log.read_bytes()
            for line in raw.splitlines():
                if b"EXT4-fs (vdb): mounted filesystem" in line:
                    lines.append(dict(line=line.decode("ascii"), log_sha256=sha256(raw).hexdigest()))
        if not lines and r["backend"] == "agentenv-upstream":
            # The upstream runner has no retained serial console.
            lines.append(dict(line=None, log_sha256=None))
        check(len(lines) == 1, "missing root mount evidence for " + str(path.parent))
        dest = path.with_name("mount.json")
        info = dict(run_id=r["run_id"], **lines[0])
        if dest.exists():
            check(info == json.loads(dest.read_bytes()), "changed mount evidence")
        else:
            with dest.open("x") as f:
                json.dump(info, f)


def validate_cell(folder, tables):
    phase, app, arm = folder.parts[-3:]
    diagnostic = phase in ("diagnostic", "ownership")
    raw = (folder / "result.json").read_bytes()
    r = json.loads(raw)
    graph = fragment(app, diagnostic)
    flags = controls(app, arm, diagnostic)
    key = dict(case="/".join(folder.parts[-3:]), phase=phase, app=app, arm=arm)
    m = metrics.metrics(r)
    variant = arm if arm in ("A", "M") else "C"
    cleanup = r["service_cleanup"]
    check(graph == json.loads((folder / "graph.json").read_bytes()) and graph["digest"] == r["graph_id"]
          and graph["input"]["input_digest"] == r["input_digest"]
          and r["variant"] == variant and r["app"] == app and r["treatment"] == arm
          and r["wait"] == "recorded" and not r["reclaim"] and m["cap_gib"] == CAPS[LABELS[app]]
          and r["depth"] == 2 and r["peak_live"] == graph["capacity"]
          and not cleanup["unreleased_snapshot_count"] and not cleanup["unreleased_sandbox_handles"]
          and r["confirmation"] == "same_host" and r["prepared_cache_verified"]
          and r["memory_limits"]["memory.swap.max"] == "0" and not m["oom"] and not m["oom_kill"]
          and r["memory_mib"] == 8192 and flags == r["switches"]
          and diagnostic == ("next_samples" in r) == ("next_io" in r), "cell or graph mismatch")
    settings = r["vm_writeback"]
    bg = arm in ("B", "TB")
    check(settings["dirty_background_bytes"] == (BACKGROUND if bg else 0)
          and settings["dirty_background_ratio"] == (0 if bg else 10)
          and settings["dirty_ratio"] == 20 and settings["dirty_bytes"] == 0
          and settings["dirty_writeback_centisecs"] == 500 and settings["dirty_expire_centisecs"] == 3000,
          "unexpected writeback settings")
    check(r["effective"]["vmm_cache"] == ("Unsafe" if arm == "A" else "Writeback")
          and r["durable_flush"] == r["effective"]["durable_flush"] == ("unknown" if arm == "A" else True),
          "unexpected flush contract")
    events = r["events"]
    vms = {v["sandbox_id"]: v for v in r["evidence"]["vms"]}
    check(all(v["memory_mib"] == 8192 and v["vcpu"] == 2 for v in vms.values())
          and all(r["effective"][k] is True for k in ("lower_direct_io", "upper_direct_io", "vmm_direct")),
          "unexpected VM configuration")
    for io in ("rbytes", "wbytes"):
        number(r["io_delta"].get(io), io)
    check_path(events, graph)
    check_policy(r, variant if arm in ("A", "M", "C") else "C-compact")
    metrics.verify_events(graph, r)
    audit_ram(events, vms, waves=True, terminal_branch="trunk2" if app == "ruff" and not diagnostic else None)
    validate_dax(events, r["backend"], fair=True)
    saves = unique(events, "SNAPSHOT")
    cut_rows = list(cuts(r))
    fork_rows = list(metrics.forks(r))
    common = dict(**key, variant=variant, build=m["build"], run_id=m["run_id"], graph=r["graph_id"],
                  parent_graph=graph["source"], feedback_sha256=feedback_sha256(events),
                  image=r["image"]["digest"], confirmation=r["confirmation"], durable_flush=m["durable_flush"],
                  switches=m["switches"], **settings)
    if (folder / "mount.json").exists():
        mount = json.loads((folder / "mount.json").read_bytes())
        check(mount["run_id"] == m["run_id"] and
              ((arm == "A" and mount["line"] is None) or
               "EXT4-fs (vdb): mounted filesystem" in (mount["line"] or "")),
              "wrong root mount record")
        tables["mounts"].append(dict(**key, **mount))
    if arm != "A":
        validate_audit(r, json.loads((folder / "ram-verified.json").read_bytes()))
        check(list(readbacks(r)), "missing readback")
        guest = list(guest_counters(events, flags, app, arm))
        end, = [x for x in guest if x["chain_end"]]
        if flags["discard_handoff"] == "Y":
            check(end["discard_installed"] == sum_if(cut_rows, "installed_pages"), "missed targets")
        if diagnostic:
            check(set(saves) == set(r["next_io"]) == set(r["next_samples"]), "missing diagnostics")
            if app == "django":
                t = r["versions"]
                check(t["audit"] == ORIGINAL != t["g2r0"] == t["g2r1"] != t["local"]
                      and t["g2r0_pages"] == t["g2r1_pages"] and t["g2r0_pages"], "isolation failure")
            else:
                check(r["versions"]["audit"].startswith("ruff "), "restored executable")
            prev = {}
            for gen, (branch, save) in enumerate(saves.items(), 1):
                io = r["next_io"][branch]
                io_probe.validate(io)
                check(io["generation"] == gen and not io["failed_freezes"], "missing freeze")
                row, pages = samples(folder, r, save, prev)
                if branch == "g1r2":
                    check(row["checked_pages_both"], "no checked file or block reads")
                if branch == "trunk2" and arm == "TB":
                    check(row["audit_validated"], "no checked build outputs")
                prev = r["next_samples"][branch]["stats"]
                tables["targets"].append({**key, **row})
                tables["pages"].extend({**key, **x} for x in pages)
        tables["guest"].extend({**key, **x} for x in guest)
    for e, row in zip(saves.values(), cut_rows, strict=True):
        if "dax" in e:
            c = e["dax"]["capture"]
            layer = c["previous_upper"]
            body = layer["data"]["bytes"] - 4096
            index = layer["index"]["bytes"] - 4096
            check(body >= 0 and index >= 0 and index % 16 == 0, "upper file sizes")
            row.update(upper_body=body, upper_index=index, upper_records=index // 16,
                       body_per_record=body * 16 / index if index else None,
                       index_write_bytes=c["block_index"]["build"]["written_bytes"])
    for name, rows in (("cuts", cut_rows), ("forks", fork_rows), ("timeline", timeline(r))):
        tables[name].extend({**key, **x} for x in rows)
    tables["receipts"].append(dict(
        **common, sha256=sha256(raw).hexdigest(), input_digest=r["input_digest"],
        graph_input_digest=graph["input"]["input_digest"], kernel=r["guest_kernel_release"],
        kernel_sha256=r["guest_kernel_sha256"], vmm_cache=r["effective"]["vmm_cache"],
        verified_ram=arm != "A", cap_gib=m["cap_gib"], ram_mib=r["memory_mib"], vcpu=2,
        compact=r["requested"]["env"].get("IDAX_HANDOFF_COMPACT", "off"),
        feedback=sum("feedback_id" in e for e in events), cleanup=cleanup["verified"]))
    if diagnostic:
        return
    memory_rows(folder, r)
    tables["memory"].extend({**key, **x} for x in curve(r, folder))
    row = {k: m[k] for k in ("wait", "cap_gib", "reclaim", "calls", "live", "held", "depth",
             "seconds", "peak_gib", "avg_gib", "gib_s", "cpu_s", "read_mib", "write_mib",
             "tool_root_read_mib", "tool_root_write_mib", "major", "cap_hits", "saves",
             "create_ms", "max_ms", "handoff_ms", "ram_mib", "first_p50_ms", "first_p95_ms")}
    actions = [e for e in events if "before" in e]
    for e in actions:
        tables["operations"].append(dict(**key, branch=e["branch_id"], kind=e["kind"],
            index=e["index"], elapsed_ms=e["elapsed_ns"]/1e6, guest_cpu_s=e.get("guest_cpu_s"),
            read_bytes=metrics.blocks(e, "read"), write_bytes=metrics.blocks(e, "write"),
            exit_code=e["exit_code"], feedback=e["feedback_id"]))
    tables["controls"].append(dict(
        **common, **row, **guest_io(events, vms),
        tools_s=sum_if(actions, "elapsed_ns", 1e9), guest_tool_cpu_s=sum_if(actions, "guest_cpu_s"),
        exit_ms=sum_if(cut_rows, "exit_ms"), restore_ms=sum_if(fork_rows, "restore_ms"),
        writeback_mib=sum_if(cut_rows, "writeback_bytes", 2**20),
        **{k + "_ms": sum_if(cut_rows, k + "_ns", 1e6)
           for k in ("freeze", "report_free", "ram_scan", "ram_export", "ram_publish")}))


def compare(ref, result, fields):
    check(ref["confirmation"] == result["confirmation"] == "same_host"
          and ref["graph"] == result["graph"] and ref["feedback_sha256"] == result["feedback_sha256"]
          and ref["image"] == result["image"], "unpaired trials")
    for name in fields:
        a, b = ref.get(name), result.get(name)
        known = a is not None and b is not None
        yield dict(app=result["app"], arm=result["arm"], reference=ref["arm"], metric=name,
                   baseline=a, value=b, delta=b-a if known else None,
                   delta_pct=100 * (b/a - 1) if known and a else None,
                   confirmation=result["confirmation"], same_flush=type(ref["durable_flush"]) is bool
                   and ref["durable_flush"] is result["durable_flush"])


def report(root, dest, final="TB", partial=False):
    tables = defaultdict(list)
    for kind in ("cost", "diagnostic"):
        for path in sorted((root / kind).glob("*/*/result.json")):
            validate_cell(path.parent, tables)
    check(tables["receipts"], "empty input")
    integrated = {(r["build"], r["kernel_sha256"]) for r in tables["receipts"] if r["arm"] != "A"}
    check(len(integrated) == 1, "mixed integrated binaries")
    for app in PATHS:
        rows = {r["arm"]: r for r in tables["controls"] if r["app"] == app}
        if not partial:
            check(set(rows) == {"A", "M", "C", "W", final}, "missing cost controls")
        if final in rows:
            for arm, ref in rows.items():
                if arm == final:
                    continue
                tables["comparisons"].extend(compare(ref, rows[final], COSTS))
                for table, fields in (("cuts", ("create_ms", "exit_ms", "freeze_ns", "handoff_ns",
                         "report_free_ns", "ram_scan_ns", "ram_export_ns", "ram_publish_ns",
                         "ram_bytes", "writeback_bytes", "installed_pages", "upper_body", "upper_index")),
                         ("forks", ("restore_ms", "first_ms", "first_read_bytes", "first_write_bytes"))):
                    def by_branch(label):
                        return {x["branch"]: x for x in tables[table] if x["app"] == app
                                and x["phase"] == "cost" and x["arm"] == label}
                    candidate = by_branch(final)
                    for branch, baseline in by_branch(arm).items():
                        changes = compare({**ref, **baseline}, {**rows[final], **candidate[branch]}, fields)
                        tables["point_comparisons"].extend(dict(branch=branch, **x) for x in changes)
    if not partial:
        locked = (root / "locked.json").read_bytes()
        recipe = json.loads(locked)
        check(recipe["final"] == final and recipe["background"] == BACKGROUND
              and recipe["graphs"] == {app: fragment(app)["digest"] for app in PATHS}
              and recipe["caps"] == {app: CAPS[LABELS[app]] for app in PATHS}
              and recipe["wait"] == "recorded" and not recipe["reclaim"]
              and recipe["target_sha256"] == sha256((root / "target.json").read_bytes()).hexdigest(),
              "changed cost recipe")
        cases = {r["case"] for r in tables["receipts"]}
        check(cases == {r["case"] for r in tables["mounts"]}, "missing root mount records")
        expected = {"django/W", "django/T", "django/fault", "ruff/W", "ruff/B", "ruff/" + final}
        check({"diagnostic/" + case for case in expected} <= cases, "incomplete mechanism trials")
        for r in tables["receipts"]:
            check(r["build"] == recipe["upstream" if r["arm"] == "A" else "build_id"],
                  "build differs from recipe")
            if r["phase"] == "cost":
                check(recipe["switches"][r["arm"]] == controls(r["app"], r["arm"], False),
                      "changed switches")
            r["recipe_sha256"] = sha256(locked).hexdigest()
        for app in PATHS:
            check(len({(r["feedback_sha256"], r["image"], r["input_digest"]) for r in tables["receipts"]
                       if r["app"] == app}) == 1, "diagnostic and cost workloads differ")
    dest.mkdir(exist_ok=True, parents=True)
    if tables["targets"]:
        io_probe.export(root / "diagnostic", dest)
    for name, rows in tables.items():
        metrics.dump(dest / (name + ".csv"), rows)
    print({k: len(v) for k, v in tables.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--final", default="TB")
    parser.add_argument("--partial", action="store_true")
    parser.add_argument("--preserve-mounts", action="store_true")
    opts = parser.parse_args()
    if opts.preserve_mounts:
        preserve_mounts(opts.root.resolve())
    report(opts.root, opts.dest, opts.final, opts.partial)
