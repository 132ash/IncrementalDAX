"""Recompute the wave measurements from a verified private diagnostic replay."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import blocks, dump, metrics, quality, verify_events
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.source_ranges import offsets, union
from evaluation.workloads.runner.vm.dax_evidence import validate_dax


def linked(entries):
    return {(*r["identity"], r["generation"]): r["allocated"] for r in entries}


def page_bytes(mask, *, full):
    """Count aligned pages with all eight marked sectors, or at least one."""
    for shift in (8, 16, 32):  # masks use one byte per sector
        mask = (mask & (mask >> shift)) if full else (mask | (mask >> shift))
    return mask.to_bytes((mask.bit_length() + 7) // 8, "little")[::8].count(1) * 4096


class LbaGroups:
    """Split newly published offsets in guest block order, without future accesses."""
    def __init__(self, size, sectors):
        self.groups = [bytearray(size // 512) for _ in range(4)]
        self.sectors = sectors
        self.used = self.index = 0

    def __call__(self, lba, offset, span):
        while span:
            # Move to the next quartile only on a guest 4 KiB boundary.
            if lba % 8 == 0:
                self.index = min(3, self.used * 4 // self.sectors)
            n = min(span, 8 - lba % 8)
            self.groups[self.index][offset:offset + n] = b"\x01" * n
            self.used += n
            lba, offset, span = lba + n, offset + n, span - n

    def masks(self, full):
        parts = [int.from_bytes(group, "little") for group in self.groups]
        check(self.used == self.sectors == full.bit_count()
              and (parts[0] | parts[1] | parts[2] | parts[3]) == full, "aliased or missing sectors")
        return parts


def group_cost(groups, live, n):
    """Whole groups that could leave, and live page reads for all other mixed groups."""
    retired = read = 0
    for key, mask in live.items():
        parts = groups[key]
        check(mask & ~sum(parts) == 0, "new reference outside published source ranges")
        for start in range(0, 4, 4 // n):
            group = sum(parts[start:start + 4 // n])
            remain = group & mask
            if not remain:
                retired += group.bit_count() * 512
            elif remain != group:
                read += page_bytes(remain, full=False)
    return retired, read


def summarize(graph, run, trace):
    captures = {e["branch_id"]: e["dax"]["capture"] for e in run["events"] if e["kind"] == "SNAPSHOT"}
    writes = defaultdict(Counter)
    for event in run["events"]:
        if "before" in event:
            writes[event["branch_id"]][event["kind"]] += blocks(event, "write")
    labels = [k for w in graph["waves"] for k in w["release"]]
    check(labels == [e["branch_id"] for e in run["events"] if e["kind"] == "RELEASE"],
          "unexpected release order")
    held, first, ever, groups = {}, {}, {}, {}
    rows, bodies = [], []
    records = list(map(json.loads, (trace / "waves.jsonl").read_bytes().splitlines()))
    # Once the split could force a compaction, later roots are not comparable.
    max_bodies = 0
    for i, (wave, row) in enumerate(zip(graph["waves"], records, strict=True)):
        saves = {p["save"] for p in wave["paths"] if p["save"]}
        check(row["graph"] == graph["digest"] and saves == row["saved"].keys(), "wrong wave")
        for label, root in row["saved"].items():
            cap = captures[label]
            expected = [(s["slot"], s["identity"], s["bytes"], s["live_bytes"]) for s in cap["sources"]]
            observed = [(j, s["identity"], s["bytes"], root["source_sectors"][j] * 512)
                        for j, s in enumerate(root["sources"]) if s]
            check(expected == observed and root["generation"] == cap["generation"],
                  "different source table or generation")
            keys = {j: (*s["identity"], s["generation"]) for j, s in enumerate(root["sources"]) if j and s}
            max_bodies = max(max_bodies, len(keys))
            visitors = {j: LbaGroups(root["sources"][j]["bytes"], root["source_sectors"][j])
                        for j, key in keys.items() if key not in groups}
            held[label] = offsets(root, trace, visitors=visitors)
            for j, visitor in visitors.items():
                groups[keys[j]] = visitor.masks(held[label][keys[j]])
        before, _ = union(held.values())
        current = linked(row["before"])
        for key, mask in before.items():
            first.setdefault(key, i)
            ever[key] = ever.get(key, 0) | mask
        for label in wave["release"]:
            del held[label]
        check(sorted(held) == row["held"], "different retained roots")
        live, shared = union(held.values())
        after = linked(row["after"])
        following = records[i + 1] if i + 1 < len(records) else None
        next_links = linked(following["after"]) if following else {}
        exited = before.keys() - live.keys()
        dead = {k: ever[k] & ~mask for k, mask in live.items()}
        lost = {k: mask.bit_count() * 512 for k, mask in dead.items()}
        full = {k: page_bytes(mask, full=True) for k, mask in dead.items() if mask}
        mixed = {k: page_bytes(live[k], full=False) for k in full}
        split2, read2 = group_cost(groups, live, 2) if 2 * max_bodies + 1 < 24 else (None, None)
        split4, read4 = group_cost(groups, live, 4) if 4 * max_bodies + 1 < 24 else (None, None)
        for key, mask in live.items():
            bodies.append(dict(wave=i, first_wave=first[key], allocated=after[key],
                               live=mask.bit_count() * 512, stranded=lost[key],
                               full_dead_pages_bytes=full.get(key, 0), mixed_read=mixed.get(key, 0)))
        compact = [captures[k]["compaction"] for k in saves if captures[k]["compaction"]]
        totals = sum((writes[p["id"]] for p in wave["paths"]), Counter())
        branches = [p for p in wave["paths"] if p["save"]]
        rows.append(dict(
            wave=i, paths=len(wave["paths"]), saves=len(saves), releases=len(wave["release"]),
            pruned=sum(p.get("decision") == "prune" for p in wave["paths"]),
            held=len(held), sources=len(live),
            pre_allocated=sum(current[k] for k in before),
            allocated=sum(after[k] for k in live),
            live=sum(b.bit_count() * 512 for b in live.values()), shared=shared,
            stranded=sum(lost.values()), initial_stranded=sum(v for k, v in lost.items() if first[k] == 0),
            mixed_live=sum(live[k].bit_count() * 512 for k, v in lost.items() if v),
            full_dead_pages_bytes=sum(full.values()), mixed_read=sum(mixed.values()),
            lba2_exit=split2, lba2_read=read2, lba4_exit=split4, lba4_read=read4,
            exited=sum(current[k] for k in exited),
            still_linked=sum(after.get(k, 0) for k in exited),
            next_linked=sum(next_links.get(k, 0) for k in exited) if following else None,
            next_barrier_ns=following["before_ns"] - row["after_ns"] if following else None,
            compactions=len(compact), copied=sum(c["copied_bytes"] for c in compact),
            tool_writes=totals["TOOL"], score_writes=totals["SCORE"],
            terminal_writes=totals["ARTIFACT"] + totals["VERIFY"],
            saved_path_writes=sum(writes[p["id"]].total() for p in branches),
        ))
    check(not held and set(captures) == set(labels), "unreleased or unexpected root")
    return rows, bodies


def report(graph_path, directory, dest):
    graph = read_graph(graph_path)
    raw = (directory / "result.json").read_bytes()
    run = json.loads(raw)
    check(run["source_trace"] and run["wait"] == "recorded" and not run["reclaim"]
          and run["graph_id"] == graph["digest"], "expected diagnostic replay")
    verify_events(graph, run)
    check_policy(run, "C")
    check(list(readbacks(run)), "missing guest readback")
    dax = validate_dax(run["events"], run["backend"], fair=True)
    m = metrics(run)
    rows, bodies = summarize(graph, run, directory / "source-trace")
    check(dax["compact_copy_bytes"] == sum(r["copied"] for r in rows), "compaction mismatch")
    dest.mkdir(parents=True, exist_ok=False)
    dump(dest / "waves.csv", rows)
    dump(dest / "bodies.csv", bodies)
    print(json.dumps(dict(graph=quality(graph), result_sha256=hashlib.sha256(raw).hexdigest(),
                          metrics=m, dax=dax), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("graph", type=Path)
    parser.add_argument("replay", type=Path)
    parser.add_argument("dest", type=Path)
    args = parser.parse_args()
    report(args.graph, args.replay, args.dest)
