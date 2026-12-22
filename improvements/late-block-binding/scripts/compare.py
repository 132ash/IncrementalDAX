"""Rebuild address-free Django comparisons from the one-slot T diagnostics."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.checkpoint import io_probe, report
from evaluation.checkpoint.measurements import feedback_sha256
from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.run import controls, fragment
from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump, metrics, verify_events
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.vm.dax_evidence import validate_dax
from . import history as h

MODES = {"off": 0, "copy": 1, "bind": 2, "reject": 3}
CLOCKS = "select_ns write_ns alloc_ns request_ns ack_ns done_ns convert_ns".split()
READERS = ("g1r2", "g2r0", "g2r1")


def identity(row):
    return row["device"], row["inode"], row["offset"]


def overlaps(stream, p):
    """Independently check every sector from first write through successful freeze."""
    meta, data = stream
    left, right = p.sector * 512, p.sector * 512 + PAGE
    counts = dict(Q=0, K=0, J=0)
    for seq, (sector, size, _, _, error, tag) in enumerate(RECORD.iter_unpack(data), meta["start"] + 1):
        if seq > meta["cut"]:
            break
        kind = chr(tag)
        if seq < p.first or kind not in counts or not size:
            continue
        start = sector * 512
        if start < right and start + size > left:
            check(not error and start <= left and start + size >= right and seq > p.bio,
                  "early, partial or failed ordinary write")
            counts[kind] += 1
    check(counts["Q"] == counts["J"] + counts["K"] and counts["J"] == p.retries
          and counts["K"] == int(p.verified_io), "unresolved ordinary writes")
    return counts["K"] * PAGE


def classify(late, p, source, digest, ordinary_bytes):
    """Determine completion from observed operations, then check the requested arm."""
    variant = late["variant"]
    ordinary = h.ordinary(p) == "ordinary"
    check(not p.error and not p.prior_io and p.added < p.first == p.version < p.allocated < p.bio
          and p.added and not p.changed and not p.replaced and p.attrs == 7 and p.conversion == 1
          and p.mapping == p.sector and p.sector > 0 and p.sector % 8 == 0
          and p.size == PAGE and ordinary_bytes == PAGE * ordinary, "ambiguous page version")
    if variant == "off":
        check(ordinary, "missing ordinary control")
        return "ordinary"
    guest, vm, native = (late[k] for k in ("guest", "vmm", "native"))
    mode, op, reply = guest["mode"], guest["op"], guest["reply"]
    logical = p.sector * 512
    times = [0, *(guest[k] for k in CLOCKS)]
    check(mode == MODES[variant] and all(a < b for a, b in zip(times, times[1:]))
          and guest["block"] * PAGE == logical and guest["pfn"] == p.pfn
          and guest["reserved_blocks"] > 0 and guest["sha256"] == digest
          and all(guest[k] == 1 for k in ("reserved", "delayed", "full", "new", "unwritten", "converted"))
          and not any(guest[k] for k in ("held", "stale", "error", "truncated")), "guest evidence")
    check(not vm["armed"] and not vm["rejected"] and vm["logical"] == logical
          and (op, reply) == (vm["op"], vm["reply"]) and vm["copy_bytes"] == ordinary_bytes,
          "inconsistent VMM completion")
    origin = identity(late["origin"])
    check(origin == identity(native) and origin[2] >= PAGE and not origin[2] % PAGE
          and native["query"] == logical and native["logical"] == (logical if op else None)
          and native["sealed"] and not native["trace_errors"] and not native["write_errors"]
          and native["slot_write_bytes"] == 0 and native["ordinary_bytes"] == ordinary_bytes
          and native["ordinary_before"] == 0 and native["ordinary_after"] == int(ordinary)
          and 0 <= native["writes_at_request"] <= native["writes"], "native block accounting")
    prefix = ["reserved", "received", "vmm_revoked"]
    suffix = ["replied", "sealed"]
    if op == 1:
        check(mode == 2 and reply == 1 and not ordinary and not p.first_issue and not p.retries
              and not guest["submitted"] and not guest["fallback"] and guest["exclusive"]
              and guest["refs"] == 4 and native["state"] == "bound" and source == origin
              and native["payload_bytes"] == 0 and native["index_bytes"] == 16
              and native["events"] == prefix + ["payload_synced", "index_verified", "index_synced"] + suffix,
              "not a confirmed reference submission")
        return "bound"
    state = "rejected" if op == 2 else "cancelled"
    check((op == 0 or (op == 2 and mode == 3)) and reply == 0 and ordinary
          and guest["submitted"] and guest["fallback"] == int(mode != 1 or not guest["exclusive"])
          and source != origin and native["state"] == state
          and native["payload_bytes"] is None and native["index_bytes"] is None
          and native["events"] == prefix + [state, "released"] + suffix, "unverified ordinary fallback")
    return "fallback" if guest["fallback"] else "copy"


def restored(rows, source, digest, sector):
    check(set(rows) == {*READERS, "audit"}, "missing restore check")
    for row in rows.values():
        check(identity(row) == source and row["block"] * 8 == sector and type(row["resident"]) is bool
              and row["sha256"] == row["file"] == row["raw"] == digest, "restored version differs")
    return sum(rows[b]["resident"] for b in READERS)


def readers(streams, captures, key, source):
    """Require logical read and DAX demand in one command, respecting intervening mutations."""
    logical, dax = [], []
    for b in READERS:
        meta, data = streams[b]
        parent = meta["parent"]
        middle = None if parent == "g0r2" else streams[parent]
        for op in meta["ops"]:
            part = dict(meta, ops=[op])
            if key not in h.read_keys((part, data), [key], middle):
                continue
            if b not in logical:
                logical.append(b)
            if source in h.demand_offsets(part, data, captures[parent]):
                dax.append(b)
                break
    return " ".join(logical), " ".join(dax)


def target(result, streams, captures, cut, pages, matched):
    late = result["late"]
    variant = late["variant"]
    key, p = cut.first["first_full_head"]
    check(pages.get(key) is p, "first complete head did not survive")
    if variant != "off":
        g = late["guest"]
        check(key == (g["ino"], g["generation"], g["index"]), "different first write selected")
    rows = result["next_samples"]["g0r2"]["pages"]
    sample, = [r for r in rows if (r["ino"], r["igen"], r["index"]) == key]
    check(key in matched and sample["original_sha256"] == sample["source_sha256"], "missing source match")
    source = matched[key]
    digest = sample["original_sha256"]
    ordinary = overlaps(streams["g0r2"], p)
    verdict = classify(late, p, source, digest, ordinary)
    logical, dax = readers(streams, captures, key, source)
    row = dict(variant=variant, verdict=verdict, add=p.added, write=p.first, census=p.census,
               delayed_at_scan=bool(p.state & h.w.DELAY), allocation=p.allocated, pre_bio=p.bio,
               issue=p.first_issue or None, retries=p.retries, done=p.completed or None,
               ordinary_bytes=ordinary, ram_record=sample["ram_record"], ram_bytes=sample["ram_export_bytes"],
               duplicate_bytes=sample["ram_target_bytes"], readers=logical, dax_readers=dax)
    if variant != "off":
        native, vm = late["native"], late["vmm"]
        row.update(origin_match=source == identity(late["origin"]), op=g["op"], reply=g["reply"],
                   exclusive=g["exclusive"], submitted=g["submitted"], converted=g["converted"],
                   native_bytes=native["ordinary_bytes"], slot_bytes=native["slot_write_bytes"],
                   bind_payload=native["payload_bytes"], bind_index=native["index_bytes"],
                   vmm_copy=vm["copy_bytes"], pte_before_discard=vm["pte_before_discard"],
                   resident=restored(late["restored"], source, digest, p.sector))
    return row


def summarize(variant, branch, cut, pages, streams, captures, matched, selected):
    delayed = {k for k, p in pages.items() if p.status(cut.end) == "dirty_pending" and p.state & h.w.DELAY}
    full = {k for k in delayed if pages[k].size == PAGE}
    logical, dax = set(), set()
    for meta, data in streams.values():
        if meta["parent"] == branch and meta["ops"]:
            seen = h.read_keys((meta, data), pages)
            demand = h.demand_offsets(meta, data, captures[branch])
            logical.update(seen)
            dax.update(k for k in seen & matched.keys() if matched[k] in demand)
    bound = int(selected.get("verdict") == "bound")
    ordinary = sum(p.verified_io for p in pages.values())
    invalid = cut.invalid
    check(invalid.total() == cut.stats["invalidated_pages"], "unbalanced invalidations")
    missing = cut.stats["unknown_pages"] + cut.stats["unlinked_pages"]
    return dict(variant=variant, branch=branch, modified=len(pages) + invalid.total() + missing,
                invalidated=invalid.total(), no_bio_seen=invalid["no_bio_seen"],
                invalid_completed=invalid["completed"], invalid_unknown=invalid["unknown"],
                missing=missing, live=len(pages), delayed=len(delayed), full=len(full),
                new_full=sum(cut.classes.get(k[:2]) == "new" for k in full),
                selected=int(bool(selected) and variant != "off"), attempted=int(selected.get("op") in (1, 2)),
                bound=bound, fallback=int(selected.get("verdict") == "fallback"), ordinary=ordinary,
                io_unknown=len(pages) - ordinary - bound, retries=sum(p.retries for p in pages.values()),
                read=len(logical), dax=len(dax), dax_bytes=len(dax) * PAGE,
                read_unmatched=len(logical - matched.keys()), bound_dax=int(bound and "g1r2" in selected["dax_readers"]))


def application(folder, tables):
    variant = folder.name
    raw = (folder / "result.json").read_bytes()
    result = json.loads(raw)
    m = metrics(result)
    graph = fragment("django", True)
    events = result["events"]
    flags = controls("django", "T", True)
    check(result["late"]["variant"] == variant and result["confirmation"] == "same_host"
          and m["graph"] == graph["digest"] and m["wait"] == "recorded" and m["cap_gib"] == 4
          and not m["reclaim"] and not m["oom"] and not m["oom_kill"] and m["durable_flush"] is True
          and result["effective"]["vmm_cache"] == "Writeback" and result["memory_mib"] == 8192
          and all(v["vcpu"] == 2 and v["memory_mib"] == 8192 for v in result["evidence"]["vms"])
          and all(result["switches"][k] == v for k, v in flags.items())
          and result["vm_writeback"] == dict(dirty_background_bytes=0, dirty_background_ratio=10,
              dirty_ratio=20, dirty_bytes=0, dirty_writeback_centisecs=500, dirty_expire_centisecs=3000),
          "different diagnostic configuration")
    verify_events(graph, result)
    report.check_path(events, graph)
    check_policy(result, "C-compact")
    check(list(readbacks(result)) and list(report.guest_counters(events, flags, "django", "T")), "guest switches")
    validate_audit(result, json.loads((folder / "ram-verified.json").read_bytes()))
    validate_dax(events, result["backend"], fair=True)
    streams, captures = {}, {}
    modules = set()
    for wave in graph["waves"]:
        for path in wave["paths"]:
            b, parent = path["id"], path["parent"]
            start = streams[parent][0]["cut"] if parent else 0
            meta, data, info = archive(folder, path, events, start)
            modules.add(info["module_sha256"])
            streams[b] = meta, data
    check(len(modules) == 1, "different probes")
    tables["receipts"].append(dict(variant=variant, run=m["run_id"], result_sha256=sha256(raw).hexdigest(),
        build=m["build"], kernel=result["guest_kernel_sha256"], probe=modules.pop(),
        graph=m["graph"], image=result["image"]["digest"], feedback=feedback_sha256(events)))
    prev, device = {}, None
    saves = [e for e in events if e["kind"] == "SNAPSHOT"]
    for save in saves:
        b = save["branch_id"]
        capture = captures[b] = save["dax"]["capture"]
        check(capture["payload_copy_bytes"] == 0 and not capture["compaction"], "unexpected seal copy")
        report.samples(folder, result, save, prev)
        prev = result["next_samples"][b]["stats"]
    for b, capture in captures.items():
        meta, data = streams[b]
        cut = h.Cut()
        pages = cut.replay(RECORD.iter_unpack(data), meta)
        check(device is None or cut.markers["S"][2] == device, "changed guest filesystem")
        device = cut.markers["S"][2]
        io = result["next_io"][b]
        io_probe.validate(io)
        list(h.analysis.reconcile(cut, io, result["next_io"].get(meta["parent"])))
        matched, _, _ = h.samples(folder, b, result, capture, pages)
        selected = {}
        if b == "g0r2":
            selected = target(result, streams, captures, cut, pages, matched)
            tables["targets"].append(selected)
        tables["cuts"].append(summarize(variant, b, cut, pages, streams, captures, matched, selected))


def compare(root, out):
    tables = defaultdict(list)
    for variant in MODES:
        folder = root / variant
        if folder.is_dir():
            application(folder, tables)
    check(len({tuple(r[k] for k in ("build", "kernel", "probe", "graph", "image", "feedback"))
               for r in tables["receipts"]}) == 1, "missing or unpaired diagnostics")
    out.mkdir(mode=0o700)
    for name, rows in tables.items():
        dump(out / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    compare(**vars(parser.parse_args()))
