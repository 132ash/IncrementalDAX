"""Audit branch-local release, automatic compaction and real application costs."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path

from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.stream import RECORD
from evaluation.checkpoint.report import check_path
from evaluation.checkpoint.run import LABELS, fragment
from evaluation.workloads.runner.audit import check_version, readbacks
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.metrics import metrics, dump, verify_events
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.source_ranges import offsets
from evaluation.workloads.runner.vm.dax_evidence import validate_dax
from .first_write import mutations

edges = import_module("improvements.file-lifecycle.scripts.edges")
layout = import_module("improvements.file-lifecycle.scripts.layout")
LONG = "ruff-patr-long"


def discarded(operations, sectors):
    """Reconstruct only the successful, ordered prefix. Never issue requests."""
    saw, final = set(), set()
    for op, sector, count in operations:
        check(sector + count <= sectors and sector % 8 == count % 8 == 0,
              "out-of-range or partial block, cannot classify as a whole page")
        pages = range(sector // 8, (sector + count) // 8)
        if op == "D":
            saw.update(pages)
            final.update(pages)
        elif op in ("A", "W"):
            final.difference_update(pages)
        else:
            check(op == "F" and sector == count == 0, "unknown operation")
    return saw, final


def confirm_zero(root, directory, final):
    """Explicit ZERO must cover all eight sectors. Missing leaves are holes."""
    covered = bytearray(root["image_bytes"] // 512)

    def zero(first, n):
        covered[first:first+n] = b"\1" * n

    offsets(root, directory, zero=zero)
    check(all(covered[b*8:b*8+8] == b"\1" * 8 for b in final),
          "discarded sector missing explicit ZERO")


def releases(directory, event, root, current, parent):
    saw, final = discarded(mutations(directory, event), root["image_bytes"] // 512)
    confirm_zero(root, directory, final)
    old = parent.index if parent else {}
    replaced = saw - final
    check(final.isdisjoint(current.index), "discarded block still refers to a body")
    result = dict(unique=len(saw), overwritten=len(replaced), final_zero=len(final),
                  zero_free=sum(current.allocated(b) is False for b in final),
                  zero_unknown=sum(current.allocated(b) is None for b in final),
                  prior_incremental=len(final.intersection(old)),
                  prior_rewritten=len(replaced.intersection(old)),
                  free_indexed=sum(current.allocated(b) is False for b in current.index),
                  alloc_unknown=sum(current.allocated(b) is None for b in current.index))
    return result, saw, final


def file_events(folder, app, graph, run, tables, layouts, saves, erased):
    streams, live = {}, {}
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name, parent = path["id"], path["parent"]
            start = streams[parent][0]["cut"] if parent else 0
            meta, data, info = archive(folder, path, run["events"], start)
            stats = edges.device_stats(meta)
            tables["devices"].append(dict(app=app, **info, **stats))
            streams[name] = meta, data
            if name not in saves:
                continue
            cut = edges.Lifetime()
            pages = cut.replay(RECORD.iter_unpack(data), meta)
            check(not cut.inflight and not any(cut.stats[k] for k in (
                "rq_errors", "unpaired", "direct_bytes", "shared_events", "H")), "ambiguous write path")
            current = layouts[name]
            written = live[name] = current.written(pages)
            if not parent:
                continue
            invalid = {k: b for k, (b, _) in live[parent].items() if k[:2] in cut.truncated}
            saw, final = erased[name]
            confirm = Counter()
            for b in invalid.values():
                if b in final:
                    state = "zero"
                elif b in saw:
                    state = "after_write"
                elif b in current.index and current.index[b] == layouts[parent].index.get(b):
                    state = "kept"
                else:
                    state = "changed"
                alloc = current.allocated(b)
                confirm[state + {True: "_used", False: "_free", None: "_unknown"}[alloc]] += 1
            tables["truncate"].append(dict(app=app, branch=name,
                files=len({k[:2] for k in invalid}), pages=len(invalid), **confirm))
            if app == "django":
                ended = cut.truncated | cut.freed | cut.created
                live[parent] = {k: v for k, v in live[parent].items() if k[:2] not in ended and k not in written}
    if app == "django":
        check(run["versions"]["replacement"] == "ok", "missing replacement/FD test")
        tables["sharing"] += edges.sharing(folder, run["versions"], layouts, live, streams,
                                          saves["g1r2"]["dax"]["capture"])


def source_rows(capture):
    if (comp := capture["compaction"]):
        return comp["pre_sources"]
    identities = {s["slot"]: s["generation"] for s in capture["allocated"]["sources"]}
    return [dict(s, sectors=s["live_bytes"] // 512, generation=identities.get(s["slot"]))
            for s in capture["sources"]]


def selection(capture):
    sources = [s for s in source_rows(capture) if s["slot"]]
    low = [s for s in sources if s["sectors"] * 5120 < s["bytes"] * 3]
    dead = sum(s["bytes"] - s["sectors"] * 512 for s in low)
    selected = [s["slot"] for s in low] if dead >= 32 << 20 else []
    comp = capture["compaction"]
    policy = capture["block_index"]["compact_policy"]
    nodes = comp["nodes_before"] if comp else capture["block_index"]["node_files"]
    check(len(sources) + 1 < 24 and nodes < 24, "slot pressure requires separate selection analysis")
    check((not comp or not policy["deferred"]) and
          (comp["plan"]["selected"] if comp else policy["deferred"]) == selected,
          "unexpected compaction decision")
    return selected


def allocations(capture):
    resources = {(b["kind"], b["slot"]): tuple(b["identity"]) for b in capture["bindings"]}
    return {(k, resources[k, r["slot"]], r["generation"]): r["bytes"]
            for k, table in enumerate(("sources", "nodes")) for r in capture["allocated"][table]}


def lineage(name, capture, objects, origins, originals):
    """Only charge a mixed output once. Keep all constituent labels if a root combined them."""
    upper = tuple(capture["previous_upper"]["data"]["identity"])
    selected = set(selection(capture))
    inputs = [(0, tuple(s["identity"]), s["generation"]) for s in source_rows(capture)
              if s["slot"] in selected]
    for k in inputs + list(objects):
        if k[0] == 0 and k[1] == upper:
            origins[k] = frozenset([name])
            originals.add(k)
    if not capture["compaction"]:
        check(all(k in origins for k in objects if not k[0]), "unexpected untraced body")
        return
    old = {tuple(s["identity"]) for s in source_rows(capture)}
    labels = frozenset().union(*(origins[k] for k in inputs))
    for k in objects:
        if not k[0] and k[1] not in old:
            check(labels and origins.setdefault(k, labels) == labels, "mixed relocation provenance")


def candidates(tables, key, wave, labels, saves, origins):
    """Tie a hit to a real shared output in a different root, including on untraced runs."""
    outputs = {}
    for name in labels:
        c = saves[name]["dax"]["capture"]
        before = source_rows(c)
        comp = c["compaction"]
        selected = selection(c)
        old = set()
        for s in before:
            if not s["slot"]:
                continue
            source = (0, tuple(s["identity"]), s["generation"])
            old.add(source)
            tables["candidates"].append(dict(**key, wave=wave, branch=name,
                origin=" ".join(sorted(origins[source])), slot=s["slot"], size=s["bytes"],
                live_sectors=s["sectors"], dead=s["bytes"] - s["sectors"]*512,
                action=("compact" if comp else "defer") if s["slot"] in selected else "keep",
                body_slots=len(before), node_slots=comp["nodes_before"] if comp else c["block_index"]["node_files"]))
        if not comp:
            continue
        fresh = {k for k in allocations(c) if not k[0]} - old
        picked = frozenset((tuple(s["identity"]), s["generation"]) for s in before if s["slot"] in selected)
        hits = comp["reuse"]["reused_bytes"]
        check((comp["reuse"]["state"] == "hit") == bool(hits)
              and comp["read_bytes"] + hits == comp["live_bytes"]
              and comp["copied_bytes"] + comp["zero_bytes"] == comp["read_bytes"],
              "inconsistent whole-page migration")
        outputs[name] = picked, fresh, hits, {tuple(s["identity"]): s["live_bytes"] for s in c["sources"]}
    for name, (picked, fresh, hits, live) in outputs.items():
        if hits:
            shared = set().union(*(pages for peer, (old, pages, reused, _) in outputs.items()
                                   if peer != name and old == picked and not reused))
            check(len(picked) == 1 and sum(live[k[1]] for k in fresh & shared) == hits,
                  "reused bytes do not match a committed sibling body")


def waves(tables, key, graph, saves, records, usage):
    """Charge by inode and generation. Keep disappearing allocations separate from additions."""
    held, known, last, ram = {}, {}, {}, {}
    origins, originals, absent = {}, set(), set()
    samples = records or usage
    check(len(samples) == len(graph["waves"]), "missing wave measurements")
    for i, wave in enumerate(graph["waves"]):
        row = records[i] if records else None
        for p in wave["paths"]:
            if name := p["save"]:
                held[name] = allocations(saves[name]["dax"]["capture"])
                lineage(name, saves[name]["dax"]["capture"], held[name], origins, originals)
                if row:
                    fresh = dict(layout.identities(row["saved"][name]))
                    absent.difference_update(fresh)
                    known.update(fresh)
                    ram[name] = set(map(tuple, row["saved"][name]["ram"]))
        candidates(tables, key, i, [p["save"] for p in wave["paths"] if p["save"]], saves, origins)

        def union():
            values = {}
            for objects in held.values():
                for ident, size in objects.items():
                    check(values.setdefault(ident, size) == size, "changed sealed allocation")
            check(len({k[1] for k in values}) == len(values), "inode reused while held")
            return values

        before = union()
        prior = sorted(held)
        ram_before = set().union(*ram.values())
        for name in wave["release"]:
            del held[name]
            ram.pop(name, None)
        after = union()
        for phase, required in (("before", before), ("after", after)):
            if row:
                check(row["held"] == sorted(held), "changed release order")
                names = ram_before if phase == "before" else set().union(*ram.values())
                stats, seen = layout.usage(row, phase, known, {k[1] for k in required} | names)
                # After a verified disappearance the same inode number can name a new file.
                # Do not assign these bytes to an old generation.
                stats["unidentified"] = 0
                for ident in absent & seen.keys():
                    charge = seen[ident]["allocated"] or 0
                    stats[known[ident]] -= charge
                    stats["unidentified"] += charge
                if not stats["missed"]:
                    absent.update(known.keys() - seen.keys())
                if key["mode"] != "reuse":
                    stats["hints"] = 0
            else:
                sample = usage[i][phase]
                check(sample["held"] == (prior if phase == "before" else sorted(held)),
                      "wrong release order")
                stats = dict(phase=phase, **{k: sample[k] for k in
                                             ("body", "index", "ram", "hints", "other_links")})
            for kind, field in enumerate(("body", "index")):
                check(stats[field] >= sum(v for k, v in required.items() if k[0] == kind),
                      "lost allocated file")
            tables["footprint"].append(dict(**key, wave=i, **stats))
        expired = before.keys() - after.keys()
        added = before.keys() - last.keys()

        def total(entries, kind=0):
            return sum(before[k] for k in entries if k[0] == kind)

        following = samples[i+1] if i+1 < len(samples) else None
        extra = {}
        if row:
            still = {k for k in expired if k[1] in seen}
            extra["seen_after"] = total(still)
            if following:
                ids = {tuple(f["identity"]) for f in following["usage_after"]["files"]}
                extra["seen_next"] = total(k for k in still if k[1] in ids)
        if following:
            def end(sample):
                return sample["after_ns"] if row else sample["after"]["at_ns"]
            extra["deadline_ms"] = (end(following) - end(samples[i])) / 1e6
        for labels in sorted({tuple(sorted(origins[k])) for k in before if not k[0]}):
            group = {k for k in before if not k[0] and origins[k] == set(labels)}
            tables["cohorts"].append(dict(**key, wave=i, origin=" ".join(labels),
                old_before=total(group & originals), old_after=total(group & originals & after.keys()),
                moved_before=total(group - originals), moved_after=total((group - originals) & after.keys())))
        tables["waves"].append(dict(**key, wave=i, held=len(held), **extra, body_before=total(before),
            business=total(added & originals), moved=total(added - originals),
            body_added=total(added), body_exited=total(expired), body_after=total(after),
            index_before=total(before, 1), index_added=total(added, 1),
            index_exited=total(expired, 1), index_after=total(after, 1)))
        last = after
    check(not held, "unreleased root")


def trace_layout(folder, key, graph, run, saves, records, tables):
    trace = folder / "source-trace"
    layouts, erased = {}, {}
    for i, (w, row) in enumerate(zip(graph["waves"], records, strict=True)):
        check(row["graph"] == graph["digest"] and
              {p["save"] for p in w["paths"] if p["save"]} == row["saved"].keys(), "wrong wave")
        for p in w["paths"]:
            if not (name := p["save"]):
                continue
            root, event = row["saved"][name], saves[name]
            c = event["dax"]["capture"]
            check(root["generation"] == c["generation"] and
                  [(j, s["identity"], s["bytes"], root["source_sectors"][j] * 512)
                   for j, s in enumerate(root["sources"]) if s] ==
                  [(s["slot"], s["identity"], s["bytes"], s["live_bytes"]) for s in c["sources"]],
                  "index differs from published root")
            current = layouts[name] = edges.Layout(trace, name, root)
            parent = layouts[p["parent"]] if p["parent"] else None
            stats, saw, final = releases(trace, event, root, current, parent)
            journal = json.loads((trace / f"{name}.ext4").read_bytes())["journal"]
            tables["release"].append(dict(**key, wave=i, branch=name, journal=journal, **stats))
            if key["app"] != LONG:
                erased[name] = saw, final
            if parent:
                refs = Counter(parent.index[b][0] for b in final.intersection(parent.index))
                for s in source_rows(c):
                    if not s["slot"]:
                        continue
                    version = (*s["identity"], s["generation"])
                    threshold = (3 * s["bytes"] - 1) // (4096 * 10)
                    dropped = refs[version]
                    tables["decisions"].append(dict(**key, branch=name, slot=s["slot"],
                        bytes=s["bytes"], live_sectors=s["sectors"], revoked=dropped,
                        needed=max(0, s["sectors"] // 8 + dropped - threshold),
                        selected=int(s["slot"] in selection(c))))
        if key["app"] == LONG:
            for name in w["release"]:
                del layouts[name]
    if key["app"] != LONG:
        file_events(folder, key["app"], graph, run, tables, layouts, saves, erased)
    if any(e["dax"]["capture"]["compaction"] for e in saves.values()):
        from .migration import analyze
        for label, data in analyze(folder, run, records).items():
            tables[label].extend(dict(**key, **r) for r in data)


def report(batch, app, tables):
    long = app == LONG
    graph = read_graph(GRAPHS / (app + ".json")) if long else fragment(app, True)
    folder = batch / ("replay" if long else "lifecycle") / app / "C"
    mode = json.loads((batch / "target.json").read_bytes())["version_mode"]
    raw = (folder / "result.json").read_bytes()
    run = json.loads(raw)
    m = metrics(run)
    diagnostic = run.get("source_trace", False)
    key = dict(app=app, mode=mode, diagnostic=int(diagnostic))
    check(m["arm"] == "C" and m["cap_gib"] == CAPS[app if long else LABELS[app]]
          and m["graph"] == graph["digest"] and not m["reclaim"] and m["wait"] == "recorded"
          and list(readbacks(run)) and m["durable_flush"] is True, "different treatment")
    events = run["events"]
    verify_events(graph, run)
    proof = json.loads((folder / "ram-verified.json").read_bytes())
    validate_audit(run, proof)
    check_version(run, mode, diagnostic, batch)
    dax = validate_dax(events, run["backend"], fair=True)
    if long:
        check(not run["switches"] and m["saves"] == 8 and m["calls"] == 44 and m["ends"] == 11
              and m["distinct_patches"] == 3 and m["depth"] == 5
              and m["passed"] == 7 and sum(e["kind"] == "SCORE" for e in events) == 39
              and sum(e["kind"] == "FORK" for e in events) == 18, "unexpected graph")
    else:
        check_path(events, graph)
    saves = {e["branch_id"]: e for e in events if e["kind"] == "SNAPSHOT"}
    exits = {e["branch_id"]: e for e in events if e["kind"] == "RETIRE"}
    check([e["branch_id"] for e in events if e["kind"] == "RELEASE"]
          == [k for w in graph["waves"] for k in w["release"]], "unexpected release order")
    for event in events:
        if event["kind"] == "FORK":
            check(exits[event["parent_branch_id"]]["end_ns"] <= event["start_ns"], "active parent")
    receipt = dict(**key, **m, **dax, result_sha256=sha256(raw).hexdigest(),
        image=run["image"]["digest"],
        guest_kernel=run["guest_kernel_sha256"], verify_ms=proof["verify_ns"] / 1e6,
        release_ms=sum(e["end_ns"]-e["start_ns"] for e in events if e["kind"] == "RELEASE") / 1e6,
        feedback=identity(sorted((e["branch_id"], e["index"], e["feedback_id"])
                                 for e in events if "feedback_id" in e)),
        exit_ms=sum(e["exit_ns"] for e in exits.values()) / 1e6,
        restore_ms=sum(e["elapsed_ns"] for e in events if e["kind"] == "FORK") / 1e6,
        rehash_ms=sum(e["timing"]["ram_rehash_ns"] for e in saves.values()) / 1e6)
    rows = []
    for name, event in saves.items():
        c, vmm = event["dax"]["capture"], event["dax"]["discard"]
        io, comp = c["native_io"], c["compaction"] or {}
        timing = event["timing"]
        before, after = c["freeze_io"]
        reuse = comp.get("reuse", {})
        policy = c["block_index"]["compact_policy"]
        rows.append(dict(**key, branch=name, generation=c["generation"],
            selected=" ".join(map(str, selection(c))), deferred=policy["deferred_live_bytes"],
            vmm_discard=vmm["completed"], vmm_bytes=vmm["sectors"] * 512, vmm_ms=vmm["elapsed_ns"]/1e6,
            native_discard=io["discards"], native_bytes=io["discard_bytes"], native_ms=io["discard_ns"]/1e6,
            sync_ms=io["sync_ns"]/1e6, barrier_io_ms=io["barrier_ns"]/1e6,
            flushes=io["flushes"], fua=io["fuas"], writes=io["write_bytes"],
            freeze_discards=after["discards"] - before["discards"],
            installed_pages=c["installed_pages"], handoff_ms=c["handoff_ns"]/1e6,
            ram_bytes=event["ram_layers"][-1]["size"], zeroed_bytes=timing["ram_zeroed_bytes"],
            export_ms=timing["ram_export_ns"]/1e6, publish_ms=timing["ram_publish_ns"]/1e6,
            digest_ms=timing["ram_rehash_ns"]/1e6,
            freeze_ms=c["stages"]["freeze_ns"]/1e6, seal_ms=c["seal_ns"]/1e6,
            writeback=c["freeze_end"] - c["freeze_start"], create_ms=event["create_ns"]/1e6,
            sources=len(c["sources"]), nodes=c["block_index"]["node_files"],
            read=comp.get("read_bytes", 0), copied=comp.get("copied_bytes", 0),
            zero=comp.get("zero_bytes", 0), compact_ms=comp.get("elapsed_ns", 0)/1e6,
            reuse=reuse.get("state", ""), reused=reuse.get("reused_bytes", 0),
            record_bytes=reuse.get("record_bytes", 0), wait_ms=reuse.get("wait_ns", 0)/1e6))
    tables["cuts"] += rows
    for label in ("freeze_ms", "seal_ms", "compact_ms", "zero", "reused", "vmm_bytes",
                  "vmm_ms", "native_bytes", "native_ms", "record_bytes", "wait_ms",
                  "export_ms", "publish_ms"):
        receipt[label] = sum(r[label] for r in rows)
    records = None
    if diagnostic:
        blob = (folder / "source-trace/waves.jsonl").read_bytes()
        receipt["trace_sha256"] = sha256(blob).hexdigest()
        records = list(map(json.loads, blob.splitlines()))
        trace_layout(folder, key, graph, run, saves, records, tables)
    receipt.pop("run_id")
    if long:
        waves(tables, key, graph, saves, records, run.get("version_usage"))
        if not diagnostic:
            all_io = [e["version_io"] for e in exits.values()]
            check(len(all_io) == 19, "missing branch exits")
            receipt.update(all_vmm_completed=sum(io["vmm"]["completed"] for io in all_io),
                           all_vmm_bytes=512 * sum(io["vmm"]["sectors"] for io in all_io),
                           all_vmm_ms=sum(io["vmm"]["elapsed_ns"] for io in all_io)/1e6,
                           all_disk_bytes=512 * sum(io["sectors"] for io in all_io),
                           all_disk_discards=sum(io["discards"] for io in all_io))
            for row in tables["footprint"]:
                if row["mode"] == mode and not row["diagnostic"] and row["phase"] == "after":
                    if row["wave"] in (2, 3, 4):
                        disk = row["body"] + row["index"] + row["hints"]
                        receipt[f'w{row["wave"]}_disk'] = disk
                        receipt[f'w{row["wave"]}_with_ram'] = disk + row["ram"]
    tables["runs"].append(receipt)


def comparisons(runs):
    by_mode = {r["mode"]: r for r in runs if not r["diagnostic"]}
    check(len(by_mode) == sum(not r["diagnostic"] for r in runs), "duplicate formal group")
    for control, mode in (("off", "discard"), ("discard", "defer"), ("discard", "reuse"),
                          ("defer", "reuse"), ("off", "reuse")):
        if control not in by_mode or mode not in by_mode:
            continue
        for metric in ("seconds", "cpu_s", "peak_gib", "gib_s", "read_mib", "write_mib", "action_root_write_mib",
                       "freeze_write_bytes", "index_write_bytes", "compact_read_bytes", "compact_copy_bytes",
                       "freeze_ms", "seal_ms", "compact_ms", "handoff_ms", "export_ms", "publish_ms",
                       "rehash_ms", "create_ms", "exit_ms",
                       "restore_ms", "first_p50_ms", "first_p95_ms", "release_ms", "all_vmm_ms", "ram_mib",
                       "w2_disk", "w3_disk", "w4_disk", "w2_with_ram", "w3_with_ram", "w4_with_ram"):
            a, b = by_mode[control][metric], by_mode[mode][metric]
            yield dict(control=control, mode=mode, metric=metric, before=a, after=b, delta=b-a,
                       percent=(b-a)*100/a if a else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dest", type=Path)
    parser.add_argument("batches", nargs="+", type=Path)
    parser.add_argument("--reverse", type=Path, nargs=2, metavar=("REUSE", "DISCARD"),
                        help="separate reverse-order confirmation of the two active policies")
    args = parser.parse_args()
    tables = defaultdict(list)
    for batch in args.batches:
        for app in ("ruff", "django", LONG):
            if (batch / ("replay" if app == LONG else "lifecycle") / app / "C/result.json").is_file():
                report(batch, app, tables)
    check(tables["runs"], "no complete runs")
    tables["comparisons"] = list(comparisons(tables["runs"]))
    if args.reverse:
        reverse = defaultdict(list)
        for batch in args.reverse:
            report(batch, LONG, reverse)
        check([(r["mode"], r["diagnostic"]) for r in reverse["runs"]] == [("reuse", 0), ("discard", 0)],
              "expected a separate formal reverse pair")
        reverse["comparisons"] = list(comparisons(reverse["runs"]))
        for label, rows in reverse.items():
            for r in tables[label]:
                r["series"] = "diagnostic" if r.get("diagnostic") else "first"
            tables[label].extend(dict(r, series="reverse") for r in rows)
    check(len({r["result_sha256"] for r in tables["runs"]}) == len(tables["runs"]), "repeated receipt")
    for app in ("ruff", "django", LONG):
        check(len({(r["build"], r["guest_kernel"], r["graph"], r["image"], r["feedback"]) for r in tables["runs"]
                   if r["app"] == app}) <= 1, "unpaired runs")
    args.dest.mkdir(exist_ok=False)
    for name, rows in tables.items():
        dump(args.dest / (name + ".csv"), rows)


if __name__ == "__main__":
    main()
