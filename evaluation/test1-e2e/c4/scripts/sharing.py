"""Audit the separate C4 diagnostic. Keep in-flight cp windows out of the stock metric."""

import argparse
import json
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
from pathlib import Path

from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.probes.writers import stable_frame
from evaluation.checkpoint.rollout import copy_probe, pages
from evaluation.checkpoint.rollout.readers import Reader, frames, steady_progress
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.run import approved_rollout, read_graph

from .memory import GRAPH, READERS

SHARDS = sha256(b"/app/shards").hexdigest()
RESTORED = sha256(b"/tmp/c4_restore_test").hexdigest()
COPIERS = ("trunk1", "trunk2", *READERS)
TOTAL = 315955910
FULL = 77137


def category(path, parents):
    seen = set()
    while path is not None:
        check(path not in seen, "cyclic path")
        seen.add(path)
        if path in (SHARDS, RESTORED):
            return "shards" if path == SHARDS else "restored"
        path = parents[path]
    return "other"


def side(folder, name, meta, register, parent):
    info = meta["cp"]
    raw = (folder / (name + ".cp")).read_bytes()
    check(
        info["module_sha256"] == register["module_sha256"]
        and info["missed"] == 0
        and info["end"] * RECORD.size == len(raw) <= RECORD.size * copy_probe.stream.ROWS
        and sha256(raw).hexdigest() == info["sha256"],
        "invalid cp stream",
    )
    start = info["start"]
    check(
        start == (parent["end"] if parent else 0)
        and (not parent or sha256(raw[: start * RECORD.size]).hexdigest() == parent["sha256"]),
        "foreign cp prefix",
    )
    cursor = start
    for op in meta["ops"]:
        check(cursor == op["cp_start"] <= op["cp_end"] <= info["end"], "unexpected cp boundary")
        cursor = op["cp_end"]
    check(cursor == info["end"], "extra cp events")
    return raw


def splices(raw, op, sizes):
    """Use only contiguous, positive splice returns. M requests may extend past EOF."""
    prefix, ready, cow, counts = Counter(), {}, set(), Counter()
    begin, end = op["cp_start"], op["cp_end"]
    for pos, (off, size, ino, gen, removed, tag) in enumerate(
        RECORD.iter_unpack(raw[begin * RECORD.size : end * RECORD.size]), begin + 1
    ):
        f, kind = (ino, gen), chr(tag)
        check(kind in "SMC" and size > 0, "invalid cp record")
        if f not in sizes:
            continue
        counts[kind] += 1
        counts[kind + "_removed"] += removed
        if kind == "C":
            check(size == 1 and removed <= 1 and off * PAGE < sizes[f], "invalid COW index")
            if removed:
                cow.add((*f, off))
        elif kind == "S":
            check(off == prefix[f] and off + size <= sizes[f], "non-contiguous source splice")
            prefix[f] += size
            for i in range(off // PAGE, prefix[f] // PAGE):
                ready[*f, i] = pos
    counts["bytes"] = sum(prefix.values())
    counts["files"] = sum(prefix[f] == size for f, size in sizes.items())
    return ready, cow, counts


def inherited_removals(folder, events, name, cut, meta, data):
    """Only the parent's prefix present in every restored child predates the fork."""
    tail = memoryview(data)[(cut.cursor - meta["start"]) * RECORD.size :]
    streams = [RECORD.iter_unpack(tail)]
    for e in events:
        if e["kind"] != "FORK" or e["parent_branch_id"] != name:
            continue
        child = e["branch_id"]
        info = json.loads((folder / (child + ".json")).read_bytes())
        check(info["start"] == cut.cursor, "child cursor mismatch")
        with (folder / (child + ".events")).open("rb") as handle:
            raw = handle.read((info["ops"][0]["start"] - cut.cursor) * RECORD.size)
        streams.append(RECORD.iter_unpack(raw))
    check(len(streams) == 4, "missing direct child")
    removed = set()
    total = 0
    for group in zip(*streams):
        if len(set(group)) != 1:
            break
        off, size, i, j, pfn, tag = group[0]
        if tag == ord("-"):
            total += size
            for idx in range(off, off + size):
                if cut.cache.resident.get((i, j, idx)) == pfn + idx - off:
                    removed.add((i, j, idx))
    return total, removed


def cut_rows(variant, layouts, cuts, readers, events, folder):
    families = {
        path: category(path, layout["path_parents"])
        for layout in layouts.values()
        for _, _, path, _ in layout["versions"]
    }
    files = {(i, j) for i, j, path, _ in layouts["trunk0"]["versions"] if families[path] == "shards"}
    sizes = {(i, j): size for i, j, size, _ in layouts["trunk0"]["files"] if (i, j) in files}
    check(
        len(sizes) == 22 and sum(sizes.values()) == TOTAL and sum(size // PAGE for size in sizes.values()) == FULL,
        "unexpected T5 shard set",
    )
    rows = []
    for n, cut in cuts.items():
        cap = next(e["dax"]["capture"] for e in events if e["kind"] == "SNAPSHOT" and e["branch_id"] == n)
        # A post-freeze removal need not be a successful IDAX install. Count
        # matching ordinary PFNs separately from the arm-wide installed total.
        meta = json.loads((folder / (n + ".json")).read_bytes())
        data = (folder / (n + ".events")).read_bytes()
        total, removed = inherited_removals(folder, events, n, cut, meta, data)
        totals = Counter()
        for off, size, i, j, pfn, tag in RECORD.iter_unpack(data[(meta["cut"] - meta["start"]) * RECORD.size :]):
            if tag in (ord("-"), ord("d")):
                totals[chr(tag)] += size
        groups = defaultdict(list)
        for k, (_, version) in cut.live.items():
            groups[families[version[1]]].append(k)
        for role, keys in sorted(groups.items()):
            if role == "shards":
                check(
                    len(keys) == FULL and all(cut.live[k] == cuts["trunk0"].live[k] for k in keys),
                    "incomplete or rewritten ancestor",
                )
            stat = Counter(cut.status.get(k) for k in keys)
            rows.append(
                dict(
                    variant=variant,
                    cut=n,
                    role=role,
                    files=len({k[:2] for k in keys}),
                    pages=len(keys),
                    ordinary_at_cut_after_D_clear=sum(k in cut.cache.resident for k in keys),
                    cleared=stat["cleared"],
                    absent_at_clear=stat["absent"],
                    skipped=stat["skipped"],
                    other_clear=len(keys) - sum(stat[t] for t in ("cleared", "absent", "skipped"))
                    if variant == "D"
                    else None,
                    inherited_removals=len(removed.intersection(keys)),
                    stock_distinct_demand_pages=sum(cut.live[k][1] in readers for k in keys),
                    all_clear_deletions=totals["d"],
                    all_post_freeze_removals=totals["-"],
                    all_inherited_removals=total,
                    installed_entire_cut=cap["installed_pages"],
                )
            )
        check("shards" in groups, "missing shard ancestry")
    return rows, sizes


def capture(reader, shot, ram, mapped, ready, cow, through, prior, lost):
    """Only count already-spliced, still-live ordinary incarnations, no speculative reads."""
    check(steady_progress(reader.ops, shot["progress"], *shot["window_ns"]), "moving window")
    reader.advance(shot["start"])
    dead = reader.advance(shot["end"])
    complete = {k for k, pos in ready.items() if pos <= through}
    stable, cleared, via_cow, sources = {}, set(), set(), {}
    for k in complete - dead - reader.changed:
        src, version = reader.live[k]
        if src in mapped:
            sources[version] = mapped[src]
        if k not in reader.cache.resident or lost.get(k, shot["end"]) < shot["end"]:
            continue
        frame = stable_frame(ram, reader.cache.resident[k])
        if not frame:
            continue
        stable[version] = frame
        if reader.cache.born.get(k) == "refill" and reader.status.get(k) == "cleared":
            cleared.add(version)
        if k in cow and k not in prior:
            via_cow.add(version)
    return len(complete), stable, cleared, via_cow, sources


def physical(group, ordered):
    """Do not compare frame IDs across runs. Encode only equality within one window."""
    items = [group[n] for n in READERS]
    known = [r[1] for r in items]
    owners = {}
    for table in known + [r[4] for r in items]:
        for version, frame in table.items():
            check(frame and owners.setdefault(frame, version) == version, "ambiguous host PFN")
    stats = Counter()
    # Bits 0..1 contain (1 + redundant frames) if all three are visible.
    # Bits 2..3 contain that number for the T5 siblings. Bit 4 confirms
    # a direct D clear on both sides, bit 5 a conversion in both readers.
    codes = bytearray()
    for v in ordered:
        a, b, c = [table.get(v) for table in known]
        ordinary = {p for p in (a, b, c) if p}
        count = bool(a) + bool(b) + bool(c)
        sources = {r[4][v] for r in items if v in r[4]}
        stats["stable_slots"] += count
        stats["physical"] += len(ordinary)
        stats["source_extra"] += len(sources - ordinary)
        if v in items[0][4] and items[0][4][v] == items[1][4].get(v):
            stats["source_siblings"] += 1
            if v in items[0][3] and v in items[1][3] and a != b and items[0][4][v] not in ordinary:
                stats["cow_with_backing"] += 1
        if count >= 2:
            stats["multi"] += 1
            stats["redundant"] += len(ordinary) - 1
            stats["shared"] += count - len(ordinary)
        code = 0
        if count == 3:
            stats["triple"] += 1
            stats["three_distinct"] += len(ordinary) == 3
            stats["one_frame"] += len(ordinary) == 1
            code = len(ordinary)
        if a and b:
            code |= len({a, b}) << 2
            stats["siblings"] += 1
            stats["sibling_duplicates"] += a != b
            if v in items[0][2] and v in items[1][2]:
                code |= 16
                stats["cleared_siblings"] += 1
                stats["cleared_duplicates"] += a != b
            if v in items[0][3] and v in items[1][3]:
                code |= 32
                stats["cow_duplicates"] += a != b
        codes.append(code)
    stats["converted_slots"] = sum(len(r[3]) for r in items)
    cols = (
        "stable_slots physical source_extra multi redundant shared triple three_distinct one_frame "
        "siblings sibling_duplicates cleared_siblings cleared_duplicates converted_slots cow_duplicates source_siblings cow_with_backing"
    ).split()
    return dict(
        **{k: stats[k] for k in cols},
        **{n + "_read": group[n][0] for n in READERS},
        **{n + "_stable": len(group[n][1]) for n in READERS},
    ), bytes(codes)


def windows(early, stock):
    for event, sample in sorted(early.items(), key=lambda item: int(item[0][2:])):
        if isinstance(sample, dict):
            check(
                set(sample) == set(READERS) and all(s["progress"] == 0 for s in sample.values()),
                "unexpected cp readers",
            )
            yield event, "inflight", sample
    for event, sample in stock.items():
        if isinstance(sample, dict) and all(n in sample and sample[n]["progress"] for n in READERS):
            yield event, "feedback", sample


def collect(folder, variant, cuts, sizes, evidence, extra, register, events):
    ordered = sorted(version for k, (_, version) in cuts["trunk0"].live.items() if k[:2] in sizes)
    samples = list(windows(extra["shots"], evidence["shots"]))
    samples.sort(key=lambda e: e[2][READERS[0]]["window_ns"][0])
    for _, _, sample in samples:
        check(len({tuple(v["window_ns"]) for v in sample.values()}) == 1, "misaligned VMs")
    streams, summaries, groups = {}, [], defaultdict(dict)
    commands = {e["event_id"]: e for e in events if "event_id" in e}
    for name in ("trunk0", "trunk1", "trunk2", *READERS, "b1p0"):
        meta = json.loads((folder / (name + ".json")).read_bytes())
        streams[name] = meta["cp"]
        cp = side(folder, name, meta, register, streams.get(meta["parent"]))
        op = meta["ops"][0]
        check(all(r["cp_start"] == r["cp_end"] for r in meta["ops"][int(name in COPIERS) :]), "unexpected later cp")
        if name not in COPIERS:
            continue
        ready, cow, totals = splices(cp, op, sizes)
        check(totals["bytes"] == TOTAL and len(ready) == FULL and totals["files"] == 22, "partial or missing cp")
        check(
            totals["S_removed"] == totals["M_removed"] == totals["C_removed"] == len(cow),
            "inconsistent cp removal accounting",
        )
        raw = (folder / (name + ".events")).read_bytes()
        cut = cuts[meta["parent"]]
        reader = Reader(cut, meta, raw, variant == "I")
        reader.advance(op["start"])
        prior = ready.keys() & reader.cache.resident.keys()
        plus, lost, stock = set(), {}, Counter()
        # Exclude a later reacquisition even after a successful splice.
        for pos, (off, size, i, j, x, k) in enumerate(RECORD.iter_unpack(raw), meta["start"]):
            if pos < op["start"] or (i, j) not in sizes:
                continue
            kind = chr(k)
            if kind in "-U":
                for page in range(off, off + size):
                    lost.setdefault((i, j, page), pos)
            if pos < op["end"]:
                stock[kind] += 1
                if kind == "+":
                    plus.update((i, j, page) for page in range(off, off + size))
        check(not (cow - plus) and not (cow & prior), "unconfirmed materialization")
        summaries.append(
            dict(
                variant=variant,
                branch=name,
                parent=meta["parent"],
                files=totals["files"],
                splice_bytes=totals["bytes"],
                full_pages=len(ready),
                splice_calls=totals["S"],
                read_iter=stock["R"],
                faults=stock["F"],
                materialize=totals["M"],
                cow_calls=totals["C"],
                cow_removed=len(cow),
                ordinary_before=len(prior),
                inserted=len(ready.keys() & plus),
                before_or_inserted=len(ready.keys() & (plus | prior)),
                direct_clear_refilled=len({k for k in plus if cut.status.get(k) == "cleared"}),
            )
        )
        if name not in READERS:
            reader.advance(op["end"])
        else:
            for event, mode, sample in samples:
                shot = sample[name]
                through = shot.get("cp_before", op["cp_end"])
                check(
                    shot["mapped"] is (variant == "I")
                    and op["cp_start"] <= through <= op["cp_end"]
                    and commands[op["event_id"]]["start_ns"] <= shot["window_ns"][0]
                    and shot["start"] >= op["start"]
                    and (
                        (mode == "inflight" and "cp_before" in shot and shot["end"] <= op["end"])
                        or (mode == "feedback" and op["end"] <= shot["start"])
                    ),
                    "outside observed command",
                )
                groups[event][name] = capture(
                    reader, shot, *frames(folder, name + "-" + event, shot), ready, cow, through, prior, lost
                )
            if reader.cursor < op["end"]:
                reader.advance(op["end"])
        check(not (ready.keys() & reader.changed), "copied source mutated")
    rows, milestones = [], {}
    for event, mode, sample in samples:
        values, codes = physical(groups.pop(event), ordered)
        progress = " ".join(f"{k}={v['progress']}" for k, v in sorted(sample.items()))
        complete = all(values[n + "_read"] == FULL for n in READERS)
        key = ""
        if complete:
            if mode == "feedback":
                key = progress
            elif "first_full_splice" not in milestones:
                key = "first_full_splice"
            if key:
                check(key not in milestones, "duplicate progress")
                milestones[key] = codes
        rows.append(
            dict(
                variant=variant,
                window=event,
                mode=mode,
                progress=progress,
                full_splice=int(complete),
                compared_at=key,
                **values,
            )
        )
    return summaries, rows, milestones, sha256(canonical(ordered)).hexdigest()


def arm(root, variant):
    src = root / "frozen" / (GRAPH + ".json")
    graph = read_graph(src)
    batch = root / (GRAPH + "-diag-" + variant)
    folder = batch / "replay" / GRAPH / pages.ARMS[variant][0]

    def read(path):
        return json.loads(path.read_bytes())

    manifest = read(root / "manifest.json")
    cfg = read(root / "copy-registration.json")
    raw = (folder / "copy.json").read_bytes()
    extra = json.loads(raw)
    result = read(folder / "result.json")
    ev = result["events"]
    evidence = read(folder / "observations.json")
    check(
        cfg["delays_ms"] == list(copy_probe.DELAYS_MS)
        and set(extra["shots"]) <= {f"cp{ms}" for ms in cfg["delays_ms"]}
        and cfg["probe_sha256"] == copy_probe.digest(Path(copy_probe.__file__))
        and src in approved_rollout(src, graph)
        and pages.build_identity(manifest) == manifest["build_id"] == cfg["build"]
        and cfg["graph"] == graph["digest"]
        and cfg["file_sha256"] == copy_probe.digest(src)
        and cfg["source_sha256"] == copy_probe.digest(copy_probe.SOURCE)
        and cfg["stock"] == manifest["standard_kvm"]["file_rq_sha256"]
        and tuple(cfg["readers"]) == READERS
        and cfg["order"] == list("SDI")
        and not cfg["cost"]
        and extra["registration"] == cfg
        and extra["run_id"] == result["run_id"]
        and sha256(raw).hexdigest() == ev[0]["copy_sha256"],
        "unregistered or changed copy capture",
    )
    data = {}

    def analyze(label, layouts, cuts, readers):
        data["cohorts"], sizes = cut_rows(label, layouts, cuts, readers, ev, folder)
        data["paths"], data["windows"], data["milestones"], data["versions"] = collect(
            folder, label, cuts, sizes, evidence, extra, cfg, ev
        )

    points, audit = pages.audit(batch, src, graph, variant, manifest, on_versions=analyze)
    data["receipts"] = [
        dict(
            variant=variant,
            digest=graph["digest"],
            build=cfg["build"],
            stock=cfg["stock"],
            companion=cfg["module_sha256"],
            versions=data["versions"],
            result_sha256=audit["result_sha256"],
            copy_sha256=ev[0]["copy_sha256"],
            observations_sha256=ev[0]["observations_sha256"],
            attempted=len(extra["shots"]),
            captured=sum(isinstance(x, dict) for x in extra["shots"].values()),
            triggers=audit["triggers"],
            completed=audit["completed"],
            moved=audit["progress_changed"],
            superseded=audit["superseded"],
            missed=0,
        )
    ]
    return data, points, audit


def matched(milestones):
    arms = "".join(milestones)
    check(arms in ("SDI", "DI"), "unsupported scope")
    common = set.intersection(*(set(m) for m in milestones.values()))
    for window in sorted(common):
        for label in ("three", "siblings", "after_clear", "after_cow", "both"):
            mask, shift = (3, 0) if label == "three" else (12, 2)
            sizes = Counter()
            for codes in zip(*(milestones[v][window] for v in arms), strict=True):
                if label in ("after_clear", "both") and not codes[-2] & 16:
                    continue
                if label in ("after_cow", "both") and not codes[-1] & 32:
                    continue
                sizes["eligible"] += 1
                n = [(x & mask) >> shift for x in codes]
                if all(n):
                    sizes["paired"] += 1
                    for v, count in zip(arms, n):
                        sizes[v] += count - 1
            k = sizes["paired"]
            yield dict(
                scope=arms,
                window=window,
                readers=label,
                candidates=sizes["eligible"],
                paired=k,
                unknown=sizes["eligible"] - k,
                **{v + "_extra_mib": sizes[v] / 256 if k and v in arms else None for v in "SDI"},
                **{v + "_minus_I_mib": (sizes[v] - sizes["I"]) / 256 if k and v in arms else None for v in "SD"},
            )


def paired_files(samples, base, expected):
    """Reproduce the stock pairing, with a small public list of known scripts."""
    names = {sha256(("/app/" + name).encode()).hexdigest(): name for name in ("compress.py", "decompress.py")}
    selected = []
    for version, group in samples[base].items():
        peers = [arm.get(version, {}) for arm in samples.values()]
        if not all(x.keys() == group.keys() and all(o[0] for o in x.values()) for x in peers):
            continue

        def count(v):
            return len({obs[0] for obs in samples[v][version].values()})

        path = names.get(version[1], "other")
        selected.append(
            dict(
                file=path,
                page=version[-1],
                readers=" ".join(sorted(group)),
                base_frames=count(base),
                I_frames=count("I"),
                I_mapped=int(all(x[1] == "mapped" for x in samples["I"][version].values())),
                base_cleared=sum(x[2] in ("cleared", "quiet_cleared") for x in group.values()),
            )
        )
    check(
        len(selected) == expected["paired"]
        and sum(x["base_frames"] - x["I_frames"] for x in selected) / 256 == (expected["G_mib"] or 0),
        "stock file attribution disagrees with totals",
    )
    return sorted(selected, key=lambda r: (r["file"], r["page"]))


def export(root, out):
    with ProcessPoolExecutor(3) as pool:
        results = dict(zip("SDI", pool.map(arm, [root] * 3, "SDI"), strict=True))
    data, points, runs = ({v: r[i] for v, r in results.items()} for i in range(3))
    pages.serial(runs.values())
    check(
        len({r["backing"] for r in runs.values()}) == 1 and len({r["versions"] for r in data.values()}) == 1,
        "different backing or T5 versions",
    )
    graph = read_graph(root / "frozen" / (GRAPH + ".json"))
    parents = {p["id"]: p["parent"] for wave in graph["waves"] for p in wave["paths"]}
    out.mkdir(exist_ok=True, parents=True)
    for key in ("receipts", "cohorts", "paths", "windows"):
        dump(out / (key + ".csv"), [row for r in data.values() for row in r[key]])
    dump(
        out / "matched.csv",
        [row for arms in ("SDI", "DI") for row in matched({v: data[v]["milestones"] for v in arms})],
    )
    baseline, files = [], []
    for v in "SD":
        for scope, samples in (("pair", {v: points[v], "I": points["I"]}), ("all", points)):
            stats = pages.aligned(samples, v, parents)
            for row in stats["points"]:
                g = row["graph"]
                at = tuple(sorted(row["progress"].items()))
                for item in paired_files({key: p[at] for key, p in samples.items()}, v, g):
                    files.append(dict(base=v, scope=scope, progress=" ".join(f"{k}={n}" for k, n in at), **item))
                baseline.append(
                    dict(
                        base=v,
                        scope=scope,
                        aligned=stats["aligned"],
                        unaligned=stats["unaligned"],
                        progress=" ".join(f"{k}={p}" for k, p in sorted(row["progress"].items())),
                        **{
                            k: g[k] for k in ("paired", "unknown", "base_redundant_mib", "I_redundant_mib", "G_mib")
                        },
                    )
                )
    dump(out / "stock.csv", baseline)
    dump(out / "stock_files.csv", files)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    export(args.batch, args.out)
