"""Rebuild only from private, stopped diagnostics. Never infer absent Shale times."""

import csv
import json
import subprocess
import sys
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluation.checkpoint.probes.records import frozen_record
from evaluation.checkpoint.files import guest
from evaluation.checkpoint.files.account import (
    classify,
    demand,
    events,
    histogram,
    pages,
    requests,
)
from evaluation.checkpoint.files.layout import placement
from evaluation.checkpoint.files.pmem import parse
from evaluation.workloads.runner.audit import check_policy
from evaluation.workloads.runner.engine import validate
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.vm.dax_evidence import validate_dax
from evaluation.workloads.runner.vm.ram import audit_ram

P = 4096
M = 1 << 20
BUILD = "6be21be02761d51647922d98189edeb54bbcd128daf6fc9b3e8ff2c68e40951e"


def load(path):
    return json.loads(path.read_bytes())


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify(directory, graph, r, a):
    check(
        r["status"] == "PASS"
        and r["service_cleanup"]["verified"]
        and r["graph_id"] == graph["digest"]
        and validate(graph) == r["depth"],
        "invalid chain",
    )
    check(
        r["build_id"] == BUILD
        and not r["effective"]["ksm"]
        and r["effective"]["durable_flush"]
        and r["memory_limits"] == {"memory.max": str(61 << 29), "memory.swap.max": "0"}
        and not r["memory_events"]["oom"]
        and r["pre_run_backing_resident_bytes"] == 0,
        "bad configuration",
    )
    check(set(a["info"]) == set(graph["jobs"]), "missing action")
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name, parent = path["id"], path["parent"]
            meta = load(directory / (name + ".json"))
            check(
                meta["parent"] == parent
                and meta["start"] == (load(directory / (parent + ".json"))["cut"] if parent else 0),
                "wrong inherited ring cursor",
            )
            if path["save"]:
                check(frozen_record(directory / (name + ".events"), meta)[0] == meta["cut"], "wrong freeze")
                stream = events(directory, name)
                marks = [
                    (t, length, attr)
                    for t, _, length, _, _, attr in stream(
                        dict(start=meta["before_save"], stop=meta["cut"])
                    )
                    if t in "SEZ"
                ]
                check(marks == [(t, 4096, 3) for t in "SEZ"], "wrong ext4 flags or freeze order")
    for name, row in a["info"].items():
        meta = load(directory / (name + ".json"))
        check(meta["module_sha256"] == graph["inputs"]["file_rq.ko"], "changed event module")
        for side in ("before", "after"):
            cfg = row[side]
            check(
                cfg["lazy"] == "Y"
                and cfg["flags"]
                == dict(
                    full_overwrite="N" if name.startswith("warmN") else "Y",
                    count_writes="Y",
                    compact_windows="N",
                    discard_handoff="N",
                    handoff_mode="0",
                    dirty_gaps="N",
                ),
                "changed guest settings",
            )
        for op in row["ops"]:
            fi = a["files"][row["file"]]
            check(
                op["ino"] == fi["ino"] and op["size"] == fi["size"] and op["mode"] == 0o640, "file changed"
            )
        events(directory, name)
    check_policy(r, r["variant"])
    validate_dax(r["events"], r["backend"], fair=True)
    audit_ram(r["events"], {v["sandbox_id"]: v for v in r["evidence"]["vms"]}, waves=True)
    validate_audit(r, load(directory / "ram-verified.json"))
    retired = {e["branch_id"]: e["end_ns"] for e in r["events"] if e["kind"] == "RETIRE"}
    for e in r["events"]:
        if e["kind"] == "FORK":
            check(retired[e["parent_branch_id"]] <= e["start_ns"], "live parent")
    check(len(retired) == len(graph["jobs"]), "missing VM exit")


def spans(label, size, op):
    n = size * M // P
    if label in ("writer", "small4", "medium", "shift", "rewrite", "zeros", "random", "warmY", "warmN"):
        start, stop = n // 4, 3 * n // 4 + (op == "shift")
    elif op in ("page", "partial"):
        start, stop = n // 2, n // 2 + 1
    elif op == "open":
        start = stop = 0
    else:
        start, stop = 0, n
    for part, a, b in (("prefix", 0, start), ("changed", start, stop), ("suffix", stop, n)):
        if b > a:
            yield part, range(a, b)


def reads(d, info, branch, graph, cap, old, new, readers, key, tables, fi):
    record = info[branch]
    file = record["file"]
    size = graph["files"][file][1]
    op = record["ops"][-1]["action"]
    pairs = {}
    seen = []
    for name in readers:
        rd = info[name]["ops"][0]
        check(rd["hashes"] == graph["hashes"][file + "/" + op]["hashes"], "wrong reader hashes")
        stream = events(d, name)
        meta = load(d / (name + ".json"))
        pre = stream(dict(start=meta["start"], stop=rd["start"]))
        file_id = (fi["ino"], fi["gen"])
        removed = sum(n for tag, _, n, i, g, _ in pre if tag == "-" and (i, g) == file_id)
        added = sum(n for tag, _, n, i, g, _ in stream(rd) if tag == "+" and (i, g) == file_id)
        rq, _, _ = requests(stream(rd), {b for b, _, _ in new})
        seen.append(demand(stream(rd)))
        if key["phase"] == "main" or (key["phase"] == "small" and len(readers) == 2):
            suffix = "isolated" if key["phase"] == "main" else "page_private"
            expected = suffix if name == readers[0] else op
            check(
                info[name]["ops"][-1]["probe"] == graph["hashes"][file + "/" + expected]["probe"],
                "wrong private or sibling bytes",
            )
        tables["readers"].append(
            dict(
                **key,
                reader=name,
                removed_before=removed,
                added_in_read=added,
                block_read_B=rq["file_read_B"],
                first_ns=rd["first_ns"],
                prefix_ns=rd["read_ns"][0],
                middle_ns=rd["read_ns"][1],
                suffix_ns=rd["read_ns"][2],
                total_ns=rd["total_ns"],
                sha256=sha256("".join(rd["hashes"]).encode()).hexdigest(),
            )
        )
    if len(readers) == 2:
        path = d / (branch + ".shared")
        check(digest(path) == record["shared"], "changed PFN evidence")
        observations = load(path)
        pairs = {(dev, ino, off): (l, r) for dev, ino, off, l, r in observations}
        check(len(pairs) == len(observations), "ambiguous PFN samples")
    for part, indices in spans(branch, size, op):
        stats = classify(old, new, indices, seen[0], seen[-1] if len(readers) == 2 else set(), pairs)
        count = stats["pages"]
        if old:
            check(stats["same_source"] == (0 if part == "changed" else count), "unexplained source change")
        upper = tuple(cap["previous_upper"]["data"]["identity"])
        published = sum(new[i][1][:2] == upper for i in indices)
        check(published == (count if part == "changed" else 0), "wrong publishing layer")
        binding = {new[i][2][:2] for i in indices}
        check(len(binding) == 1 and not stats["different"], "mixed sources or different stable PFNs")
        bind, gen = binding.pop()
        if len(readers) == 1:
            for k in ("right", "both", "shared", "different", "unpaired"):
                stats[k] = None
        else:
            check(not stats["both"] or pairs, "missing PFN observations")
        tables["sources"].append(
            dict(
                **key,
                part=part,
                first_page=indices.start,
                readers=len(readers),
                root=cap["generation"],
                binding=bind,
                generation=gen,
                published=published,
                same_lba=stats.get("same_lba"),
                same_source=stats.get("same_source"),
                **{k: v for k, v in stats.items() if k not in ("same_lba", "same_source")},
            )
        )
    if len(readers) == 2:
        return max(info[n]["ops"][0]["end_ns"] for n in readers)


def check_writes(op, calls):
    kind, size = op["action"], op["size"]
    if kind == "open":
        check(not calls and op["bytes"] == 0, "write on open")
        return
    step = {"4k": P, "random": P, "256k": M // 4, "partial": 64, "page": P, "fill": P}.get(kind, M)
    start, length = size // 4 + (kind == "shift"), size // 2
    if kind in ("partial", "page"):
        start, length = size // 2 + (2016 if kind == "partial" else 0), step
    if kind in ("fill", "new"):
        start, length = 0, size
    if kind == "random":
        calls = sorted(calls)
    check(
        len(calls) == op["calls"] == length // step
        and length == op["bytes"]
        and all(v == (start + i * step, step) for i, v in enumerate(calls)),
        "wrong pwrite spans",
    )


def time_to_save(origin, start, last, save, exit_ns):
    relative = save["create_start_ns"] - origin
    check(start <= last <= relative <= relative + save["create_ns"] <= exit_ns, "wrong clock or save order")
    return relative - start


def operation(d, record, op, file_id, old, new, key, tables):
    branch = key["branch"]
    stream = events(d, branch)
    blocks = {b for b, _, _ in new}
    result, writes, _ = requests(stream(op), blocks)
    data = [
        row
        for row in stream(op)
        if row[3:5] == file_id and row[0] in ("b", "w", "W", "P", "F", "M", "+", "-")
    ]
    calls = [(off, n) for tag, off, n, *_ in data if tag == "W"]
    mapped = [(off & 0xFFFFFFFF, k) for tag, off, _, _, _, k in data if tag == "M"]
    submitted = [(i, sector, flags) for tag, i, sector, _, _, flags in data if tag == "b"]
    match = sum(
        i < len(new) and sector == 8 * new[i][0] and not flags & 2 for i, sector, flags in submitted
    )
    if op["action"] != "mmap":
        check_writes(op, calls)
    check(
        match == len(submitted)
        and {i for i, _, _ in submitted} == {j for j, (b, _, _) in enumerate(new) if writes[b]},
        "file submission or completion mismatch",
    )
    fragments = [row[2] for row in data if row[0] == "w"]
    if op["action"] != "mmap":
        check(sum(fragments) == op["bytes"], "incomplete write_end")
    seen = demand(stream(op), (1, 2, 3))
    check(
        not any(result[k] for k in ("errors", "read_balance_B", "write_balance_B")),
        "device error or open request",
    )
    tables["requests"].append(
        dict(
            **key,
            action=op["action"],
            calls=op["calls"],
            bytes=op["bytes"],
            minor=op["minor"],
            major=op["major"],
            write_end=len(fragments),
            fragment_sizes=histogram(fragments),
            repeated_write_B=result["file_write_B"] - result["written_pages"] * P,
            other_write_B=result["completed_B"] - result["file_write_B"],
            target_dax=sum(g in seen for _, _, g in old),
            submit=len(submitted),
            mapped_submit=match,
            pending_unwritten=sum(bool(k & 1) for _, _, k in submitted),
            **result,
        )
    )
    if key["phase"] == "holes":
        counts = Counter(t for t, *_ in data)
        tables["holes"].append(
            dict(
                **key,
                file_faults=counts["F"],
                page_mkwrite=counts["P"],
                created=histogram(n for n, k in mapped if k & 1),
                created_in_submit=histogram(n for n, k in mapped if k & 5 == 5),
                unwritten=histogram(n for n, k in mapped if k & 2),
                other_maps=histogram(n for n, k in mapped if not k & 1),
                final_extents=len(record["extents"][record["file"]]),
                msync_ns=op["msync_ns"],
                fsync_ns=op["fsync_ns"],
                total_ns=op["total_ns"],
            )
        )
    return result


def analyze_trial(d, graph, r, acts, saves, name, tables):
    info = acts["info"]
    rec = info[name]
    file = rec["file"]
    fi = acts["files"][file]
    save = saves[name]
    cap = save["dax"]["capture"]
    size = graph["files"][file][1]
    key = dict(phase=graph["phase"], arm=r["variant"], branch=name)
    initial = info["base"]["sources"].get(file, [])
    old = pages(initial, saves["base"]["dax"]["capture"]["bindings"])
    new = pages(rec["sources"][file], cap["bindings"])
    check(all(src is not None for _, src, _ in old + new), "sparse source changes classification")
    check(len(new) * P == size * M and not cap["payload_copy_bytes"], "wrong sealed size or copy")
    readers = [
        k
        for k in info
        if graph["jobs"][k][1] == "read"
        and any(
            e["kind"] == "FORK" and e["branch_id"] == k and e["parent_branch_id"] == name
            for e in r["events"]
        )
    ]
    if key["phase"] == "main":
        check(
            info["original"]["ops"][0]["hashes"] == graph["hashes"]["dense/base"]["hashes"],
            "old root changed",
        )
    end = reads(d, info, name, graph, cap, old, new, readers, key, tables, fi)
    warm = rec["ops"][0]["action"] == "read"
    ops = rec["ops"][int(warm) :]
    if warm:
        access = demand(events(d, name)(rec["ops"][0]))
        check(all(g in access for _, _, g in old), "warm control missing actual demand")
    before, after = rec["before"], rec["after"]
    counts = [b - a for a, b in zip(before["writes"], after["writes"])]
    for op in ops:
        rq = operation(d, rec, op, (fi["ino"], fi["gen"]), old, new, key, tables)
    start = ops[0]["begin_ns"]
    stop = next(e["end_ns"] for e in r["events"] if e["kind"] == "RETIRE" and e["branch_id"] == name)
    timing = save["timing"]
    forks = {e["branch_id"]: e for e in r["events"] if e["kind"] == "FORK"}
    tables["chains"].append(
        dict(
            **key,
            action=op["action"],
            size_MiB=size,
            overwrite=before["flags"]["full_overwrite"],
            detached=counts[0],
            copied=counts[1],
            app_open_ns=op["open_ns"],
            app_io_ns=op["io_ns"],
            msync_ns=op["msync_ns"],
            fsync_ns=op["fsync_ns"],
            close_ns=op["close_ns"],
            app_ns=op["total_ns"],
            sum_app_ns=sum(x["total_ns"] for x in ops),
            from_request_to_save_ns=time_to_save(
                r["rollout_start_monotonic_ns"], start, op["end_ns"], save, stop
            ),
            save_ns=save["create_ns"],
            freeze_ns=cap["stages"]["freeze_ns"],
            freeze_B=cap["freeze_end"] - cap["freeze_start"],
            handoff_ns=cap["handoff_ns"],
            installed=cap["incremental_installed_pages"],
            sealed_B=cap["sealed_bytes"],
            index_B=cap["block_index"]["build"]["written_bytes"],
            compact_B=(cap["compaction"] or {}).get("copied_bytes", 0),
            ram_layer_B=save["ram_layers"][-1]["size"],
            pause_ns=timing["pause_ns"],
            ram_dirty_B=timing["ram_dirty_bytes"],
            ram_discarded_B=timing["ram_discarded_bytes"],
            ram_export_ns=timing["ram_export_ns"],
            ram_sync_ns=timing["ram_sync_ns"],
            publish_ns=timing["artifact_publish_ns"],
            writer_fork_ns=forks[name]["elapsed_ns"],
            readers_fork_span_ns=max(forks[x]["end_ns"] for x in readers)
            - min(forks[x]["start_ns"] for x in readers),
            to_parent_exit_ns=stop - start,
            both_return_ns=end - start if end else None,
        )
    )
    if key["phase"] == "small" and key["arm"] == "C":
        tables["copy"].append(
            dict(
                system="C",
                size_MiB=size,
                op=op["action"],
                old_read_B=rq["file_read_B"],
                copy_up_B=0,
                private_B=sum(x[1] != y[1] for x, y in zip(old, new)) * P,
                open_alloc_B=None,
                after_write_alloc_B=None,
                after_sync_alloc_B=None,
            )
        )


def ranges(d, graph, acts, saves, tables):
    info = acts["info"]
    base = pages(info["base"]["sources"]["f64"], saves["base"]["dax"]["capture"]["bindings"])
    n = len(base)
    for name, v in info.items():
        if name == "base":
            continue
        stream = events(d, name)
        row = v["ops"][-1]
        access = demand(stream(row))
        check(row["probe"] == graph["hashes"]["f64/" + graph["jobs"][name][1]]["probe"], "range mismatch")
        rq, _, blocks = requests(stream(row), {b for b, _, _ in base})
        installed = demand(stream(v["ops"][0])) if name.startswith("warm") else set()
        for j, i in enumerate((n // 2, 0, n - 1, n // 2 - 1, n // 2 + 1)):
            block, _, src = base[i]
            tables["ranges"].append(
                dict(
                    branch=name,
                    page=i,
                    changed=i in ((0, n - 1) if name.startswith("edges") else (n // 2,)),
                    before_dax=src in installed,
                    after_dax=src in access,
                    read_completions=blocks[block],
                    window_file_read_B=rq["file_read_B"],
                    probe_sha256=row["probe"][j],
                )
            )


def capacity(d, graph, acts, saves, tables, out):
    info = acts["info"]
    cap = saves["base"]["dax"]["capture"]
    runs = info["base"]["sources"]["data"]
    src = pages(runs, cap["bindings"])
    mm = info["base"]["before"]["mm"]
    high = max(b["offset"] + b["length"] for b in cap["bindings"])
    coverage = graph["phase"] == "coverage"
    choices = placement(runs) if coverage else None
    if coverage:
        with TemporaryDirectory(dir=out) as temp:
            binary = Path(temp) / "fixture"
            source = Path(guest.__file__).with_name("fixture.c")
            check(digest(source) == graph["inputs"]["fixture.c"], "wrong generator source")
            subprocess.run(
                ["gcc", "-O2", "-Wall", "-Werror", "-static", "-s", source, "-lcrypto", "-o", binary],
                check=True,
            )
            guest.verify_mapping(binary, temp, info)
    for name, row in info.items():
        gib = row["before"]["disk"] >> 30
        if coverage:
            if name == "base":
                continue
            op = row["mapping"]
            ids = [i for lo, hi in op["spans"] for i in range(lo, hi)]
            check(ids == choices[name], "different actual placement")
            before, after = op["before"], op["live"]
            seen = demand(events(d, name)(op), (2,))
            tables["coverage"].append(
                dict(
                    name=name,
                    pages=len(ids),
                    disk_GiB=gib,
                    windows=len({src[i][2][2] // (2 * M) for i in ids}),
                    faulted=sum(src[i][2] in seen for i in ids),
                    before=before[1],
                    live=after[1],
                    descriptor_delta_B=after[3] - before[3],
                    registration_ns=after[5] - before[5],
                    sha256=op["digest"],
                )
            )
        else:
            check(row["ops"][0]["hashes"] == graph["hashes"]["data/base"]["hashes"], "wrong capacity data")
            seen = demand(events(d, name)(row["ops"][0]))
            rd = row["read"]["mm"]
            check(mm[0] == 64 << 30 and rd[2] == 64, "aperture or page type changed")
            tables["memmap"].append(
                dict(
                    arm="C",
                    disk_GiB=gib,
                    branch=name,
                    file_pages=len(src),
                    direct=sum(g in seen for _, _, g in src),
                    windows=len({g[2] // (2 * M) for _, _, g in src}),
                    registered_pages=rd[1],
                    page_sizeof=rd[2],
                    descriptor_B=rd[3],
                    before_B=row["before"]["mm"][3],
                    after_B=row["after"]["mm"][3],
                    registration_ns=rd[5],
                    available_KiB=row["read"]["free"],
                    bindings=len(cap["bindings"]),
                    aperture_free_above_B=(63 << 30) - high,
                    slots_left=1024 - len(cap["bindings"]),
                )
            )


def pmem(d, tables, refs, fixture):
    check(load(d / "inputs.json")["fixture"] == fixture, "different pmem data generator")
    for path in sorted(d.glob("*.json")):
        if path.name == "inputs.json":
            continue
        item = load(path)
        op, size, gib = item["op"], item["size"], item["gib"]
        log = path.with_suffix(".log")
        check(
            digest(log) == item["log"]
            and item["registration"] == 1
            and f"IO DEVICE {gib * 2**21} 1\n{gib << 30}\n" in log.read_text(),
            "pmem identity or size changed",
        )
        observed = parse(log.read_text(), gib, op, size, refs)
        check(
            all(item[k] == v for k, v in observed.items()) and "oom 0" in item["vm"]["events"],
            "pmem trace disagrees with saved summary",
        )
        io = item["counts"]
        check(io["direct_io"] == size * M, "unresolved lower read")
        row = item["entries"][0]
        if op == "read":
            tables["memmap"].append(
                dict(
                    arm="pmem",
                    disk_GiB=gib,
                    branch="base",
                    file_pages=size * 256,
                    direct=io["direct_io"] // P,
                    windows=None,
                    registered_pages=gib << 18,
                    page_sizeof=64,
                    descriptor_B=gib << 24,
                    before_B=gib << 24,
                    after_B=gib << 24,
                    registration_ns=None,
                    available_KiB=item["samples"]["after"][2],
                    bindings=None,
                    aperture_free_above_B=None,
                    slots_left=None,
                )
            )
        else:
            check(
                item["copy"] == 1
                and io["cloned"] < 0
                and io["spliced"] == size * M
                and row["cuts"] == [0] + [item["entries"][-1]["blocks"] * 512] * 3
                and row["cuts"][1] >= size * M,
                "copy-up failed",
            )
            tables["copy"].append(
                dict(
                    system="Pmem+OvlFS",
                    size_MiB=size,
                    op=op,
                    old_read_B=io["direct_io"],
                    copy_up_B=io["spliced"],
                    private_B=io["spliced"],
                    open_alloc_B=row["cuts"][1],
                    after_write_alloc_B=row["cuts"][2],
                    after_sync_alloc_B=row["cuts"][3],
                )
            )
        tables["pmem"].append(
            dict(
                disk_GiB=gib,
                op=op,
                size_MiB=size,
                registered=item["registration"],
                copy_events=item["copy"],
                dax_B=io["direct_io"],
                cloned=io.get("cloned"),
                splice_B=io.get("spliced"),
                post_dax_calls=io.get("post_dax_calls"),
                peak_B=item["vm"]["peak"],
                **{
                    step + "_available_KiB": item["samples"][step][2]
                    for step in ("initial", "device", "mount", "after")
                },
                log_sha256=item["log"],
            )
        )


def summarize(root, out):
    tables = defaultdict(list)
    out.mkdir(exist_ok=True, parents=True)
    refs, fixtures, groups = {}, set(), set()
    for d in sorted((root / "files").iterdir()):
        r = load(d / "result.json")
        if r["status"] != "PASS":
            check(
                r.get("service_cleanup", {}).get("verified") and not r["rollout_started"],
                "unsummarized failed rollout",
            )
            continue
        graph, a = load(d / "graph.json"), load(d / "actions.json")
        verify(d, graph, r, a)
        phase = graph["phase"]
        group = (phase, r["variant"])
        check(group not in groups, "repeated diagnostic group")
        groups.add(group)
        fixtures.add(graph["inputs"]["fixture"])
        if phase == "small" or phase.startswith("cap"):
            for key, value in graph["hashes"].items():
                file, action = key.split("/")
                alias = ("f128" if file == "data" else file, action)
                check(refs.setdefault(alias, value) == value, "inconsistent reference digests")
        print(d.name, phase, flush=True)
        saves = {e["branch_id"]: e for e in r["events"] if e["kind"] == "SNAPSHOT"}
        for name, save in saves.items():
            c = save["dax"]["capture"]
            check(
                c["handoff_enabled"] == (r["variant"] == "C")
                and c["guest_root"]["incremental_dax"] == (r["variant"] != "S"),
                "wrong ablation",
            )
        tables["trials"].append(
            dict(
                label=d.name,
                phase=phase,
                arm=r["variant"],
                vms=len(a["info"]),
                peak_live=r["peak_live"],
                saves=len(saves),
                template_ns=saves["base"]["end_ns"],
                template_ram_B=saves["base"]["ram_layers"][-1]["size"],
                release_ns=sum(e["end_ns"] - e["start_ns"] for e in r["events"] if e["kind"] == "RELEASE"),
                elapsed_ns=r["elapsed_ns"],
                peak_B=r["memory_peak_bytes"],
                GiB_s=r["memory_gib_seconds"],
                cpu_us=r["host_total_cpu"]["usage_usec"],
                read_B=r["io_delta"]["rbytes"],
                write_B=r["io_delta"]["wbytes"],
                graph=graph["digest"],
                result=digest(d / "result.json"),
                actions=digest(d / "actions.json"),
                ram=digest(d / "ram-verified.json"),
                image=graph["input"]["spec"]["image"]["digest"],
                probe=graph["inputs"]["file_rq.ko"],
            )
        )
        if phase == "gate":
            for name, v in a["info"].items():
                tables["gate"].append(
                    dict(
                        branch=name,
                        ram_in=v["before"]["ram"],
                        ram_out=v["after"]["ram"],
                        root=saves[name]["dax"]["capture"]["generation"] if name in saves else None,
                        size=a["files"]["tiny"]["size"],
                        mode=oct(a["files"]["tiny"]["mode"]),
                        checks=sum(op["action"] == "read" for op in v["ops"]),
                        expected_digest=sha256(
                            "".join(graph["hashes"]["tiny/" + v["after"]["ram"]]["hashes"]).encode()
                        ).hexdigest(),
                    )
                )
                versions = {
                    "original": "base",
                    "left": "page",
                    "right": "page",
                    "grand": "left",
                    "published": "page",
                }
                if name in versions:
                    check(
                        v["ops"][0]["hashes"] == graph["hashes"]["tiny/" + versions[name]]["hashes"],
                        "old root or descendant changed",
                    )
                if name in ("left", "right"):
                    check(
                        v["ops"][-1]["hashes"]
                        == graph["hashes"]["tiny/" + ("left" if name == "left" else "page")]["hashes"],
                        "isolation failure",
                    )
        elif phase == "ranges":
            ranges(d, graph, a, saves, tables)
        elif phase == "coverage" or phase.startswith("cap"):
            capacity(d, graph, a, saves, tables, out)
        else:
            for name in saves:
                if name != "base":
                    analyze_trial(d, graph, r, a, saves, name, tables)
    check(
        len(fixtures) == 1
        and groups
        == {
            (phase, "C")
            for phase in (
                "gate",
                "main",
                "requests",
                "holes",
                "small",
                "ranges",
                "cap2",
                "cap8",
                "cap32",
                "coverage",
            )
        }
        | {("small", "M"), ("small", "S")},
        "wrong groups or generator",
    )
    pmem(root / "pmem" / "pm2", tables, refs, fixtures.pop())
    check(
        {(v["system"], v["size_MiB"], v["op"]) for v in tables["copy"]}
        == {
            (s, n, o)
            for s in ("C", "Pmem+OvlFS")
            for n in (4, 64, 512)
            for o in ("open", "partial", "page")
        },
        "missing small-file control",
    )
    check(
        len(tables["copy"]) == 18 and len(tables["trials"]) == 12 and len(tables["pmem"]) == 12,
        "incomplete stage",
    )
    for i in range(10):
        tables["pairs"].append(
            dict(
                planned_pair=i + 1,
                status="not_started",
                reason="no_verified_shale",
                C_sync_ns=None,
                Shale_sync_ns=None,
                C_chain_ns=None,
                Shale_chain_ns=None,
                ratio=None,
            )
        )
    for name, data in tables.items():
        with (out / (name + ".csv")).open("x") as f:
            writer = csv.DictWriter(f, fieldnames=list(data[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(data)


if __name__ == "__main__":
    summarize(*map(Path, sys.argv[1:]))
