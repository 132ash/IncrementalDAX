"""Rebuild address-free stage 0 tables from a completed W batch."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from evaluation.checkpoint.io_probe import FREEZING, WRITES
from evaluation.checkpoint.probes.records import archive, reread
from evaluation.checkpoint.pages import RECORD as SAMPLE
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.report import validate_cell
from evaluation.checkpoint.run import fragment
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.checkpoint.probes.census import Cut, DELAY, UNWRITTEN


def reconcile(cut, current, previous):
    """Children inherit Z, then complete the previous thaw on their own ring."""
    def totals(io, phases):
        counts = Counter()
        for phase in phases:
            for name, row in io["phases"][phase]["requests"].items():
                if name in WRITES:
                    check(not row["partial"] and not row["errors"], "incomplete write requests")
                    counts.update(Q=row["issued"], J=row["requeued"], K=row["completed"],
                                  Q_bytes=row["bytes"], K_bytes=row["completed_bytes"])
        return counts

    check(not any(current[k] for k in ("overflow", "no_issue", "outstanding_at_thaw",
              "missed_probes_cumulative", "fsync_errors", "journal_extents", "failed_freezes"))
          and not cut.stats["rq_errors"] and not cut.inflight and not cut.stats["unpaired"],
          "incomplete I/O evidence")
    carry = totals(previous, ("frozen", "thaw")) if previous else Counter()
    expected = totals(current, ("before",)) + carry
    actual = cut.requests["before"]
    # S is after draining writers. Only make the split if the independent
    # probe recorded no draining writes and the census did not race issue.
    check(not totals(current, ("drain",)) and not cut.requests["scan"], "overlapping writeback")
    if "blocks" in current:
        # The first completions belong to thaw on this edge. Require the
        # remaining extents to reproduce the entire independent 4 KiB map.
        check(sum(s for _, _, s in cut.completions[:carry["K"]]) == carry["K_bytes"],
              "unexpected thaw prefix")
        before, frozen = Counter(), Counter()
        for seq, off, size in cut.completions[carry["K"]:]:
            check(not off % 8 and not size % PAGE, "unaligned block")
            dest = before if seq < cut.cut else frozen
            dest.update(range(off, off + size // 512, 8))
        common = before.keys() & frozen.keys()
        counts = dict(before_pages=sum(before.values()), freeze_pages=sum(frozen.values()),
                      before_then_freeze_blocks=len(common),
                      before_then_freeze_writes=sum(frozen[k] for k in common),
                      unique_blocks=len(before.keys() | frozen.keys()),
                      untracked_pages=0, unaligned_bytes=0)
        check(all(current["blocks"][k] == v for k, v in counts.items()), "block map mismatch")
    for phase, obs, goal in (("before", actual, expected),
                             ("sync", cut.requests["sync"], totals(current, FREEZING))):
        check(all(obs[k] == goal[k] for k in ("Q", "J", "K", "Q_bytes", "K_bytes"))
              and obs["Q"] == obs["K"] + obs["J"]
              and obs["Q_bytes"] == obs["K_bytes"] + obs["J_bytes"], "request totals disagree")
        yield dict(window=phase, inherited_bytes=carry["K_bytes"] if phase == "before" else 0,
                   **{k: obs[k] for k in ("Q", "J", "K", "K_empty", "Q_bytes", "J_bytes", "K_bytes")})


def run_lengths(files):
    """Logical runs of surviving modified pages, split at file boundaries and holes."""
    counts = Counter()
    for group in files.values():
        length = 0
        previous = None
        for index in sorted(group):
            if length and index != previous + 1:
                counts[length] += 1
                length = 0
            length += 1
            previous = index
        if length:
            counts[length] += 1
    return counts


def summarize(cut, pages, reads, mapped):
    totals = defaultdict(Counter)

    def add(name, p):
        sums = totals[name]
        sums["pages"] += 1
        sums["modified_bytes"] += p.size
        sums["growth_bytes"] += p.growth
        sums["full"] += p.size == PAGE

    upper = []
    for key, p in pages.items():
        f = key[:2]
        status = p.status(cut.end)
        add("live", p)
        add(cut.classes.get(f, "existing"), p)
        if p.growth:
            add("grew", p)
        if p.size == PAGE:
            add("full", p)
        elif (key[2] + 1) * PAGE > cut.inodes[f][0]:
            add("tail", p)
        else:
            add("partial_interior", p)
        if p.census:
            add("resident", p)
        add(status, p)
        if not p.verified_io:
            add("io_unknown", p)
        elif p.completed < cut.cut:
            add("completed_before", p)
        elif p.first_issue > cut.end:
            add("issued_after_scan", p)
        if (f in cut.created and p.verified_io and p.mapping == p.sector
                and 0 < p.initialized < cut.cut):
            add("created_initialized", p)
            if p.census and p.disk == p.mapping and not p.state & (DELAY | UNWRITTEN):
                add("created_layout_at_scan", p)
        if status == "dirty_pending":
            if p.state & DELAY:
                add("all_delayed", p)
            if p.attrs == 7 and p.allocated > cut.end and p.conversion and p.verified_io:
                add("allocated_unwritten_after", p)
            reason = p.rejection(cut.inodes[f][2])
            add(reason, p)
            if reason == "guest_upper":
                upper.append(key)
                if any(key in seen for seen in reads.values()):
                    add("guest_upper_read", p)
                if key in mapped:
                    add("guest_upper_mapped", p)
        if key in mapped:
            add("mapped", p)
        for branch, seen in reads.items():
            if key in seen:
                add("read_" + branch, p)
        if reads and all(key in seen for seen in reads.values()):
            add("read_all", p)
            add("read_all_" + status, p)

    # Keep exclusions with a zero denominator visible, even on a clean cut.
    labels = ("live new truncated existing grew full tail partial_interior resident nonresident "
              "unknown_state clean writeback dirty_started dirty_pending partial replaced delayed "
              "unwritten no_layout guest_busy unconfirmed guest_upper io_unknown completed_before "
              "issued_after_scan created_initialized created_layout_at_scan all_delayed "
              "allocated_unwritten_after").split()
    if reads:
        labels += ["mapped", *("read_" + b for b in reads), "read_all",
                   "guest_upper_read", "guest_upper_mapped"]
    results = [dict(group=k, pages=totals[k]["pages"], modified_bytes=totals[k]["modified_bytes"],
                    page_bytes=totals[k]["pages"] * PAGE, growth_bytes=totals[k]["growth_bytes"],
                    full=totals[k]["full"]) for k in labels + sorted(totals.keys() - set(labels))]
    return results, upper


def pyc_page(cut, pages, children, reads):
    identities = [{(x["ino"], x["igen"], x["size"]) for x in m["pyc"]} for m in children]
    for ino, gen, size in sorted(set.intersection(*identities)):
        if cut.inodes.get((ino, gen), (None,))[0] != size:
            continue
        for index in range(size // PAGE):
            k = ino, gen, index
            p = pages.get(k)
            if (p and p.size == PAGE and p.verified_io and p.disk == p.sector and not p.replaced
                    and p.status(cut.end) == "clean" and all(k in seen for seen in reads.values())):
                return k


def target(folder, result, branch, key, p, reads, mapped, role):
    item = result["next_samples"][branch]
    samples = [(row, raw) for row, raw in zip(item["pages"], SAMPLE.iter_unpack(
        (folder / (branch + ".bin")).read_bytes()), strict=True)
        if (row["ino"], row["igen"], row["index"]) == key]
    check(len(samples) <= 1, "ambiguous sample")
    extra = dict(sampled=bool(samples))
    if samples:
        row, raw = samples[0]
        extra.update(installed=row["installed"], same_guest_frame=raw[4] == p.pfn * PAGE,
                     same_sector=row["sector"] == p.sector, source_match=row["source_match"],
                     sector_match=row["sector_match"], ram_target_bytes=row["ram_target_bytes"])
        if role == "pyc" and key[2] == 0:
            digest = row["original_sha256"]
            extra["both_file_block"] = all([*key[:2], digest, digest] in result["versions"][b + "_pages"]
                                           for b in reads)
    prior = p.prior_io or (None,) * 4
    return dict(role=role, modified_bytes=p.size, last_write_bytes=p.last_bytes,
                prior_write=prior[0], allocated=p.allocated, attrs=p.attrs, prior_submit=prior[1],
                prior_issue=prior[2], prior_done=prior[3], initialized=p.initialized, write=p.version,
                census=p.census, state=p.state, pre_bio=p.bio, conversion=p.conversion,
                first_issue=p.first_issue, retries=p.retries, final_issue=p.issue, done=p.completed,
                readers=sum(key in seen for seen in reads.values()), mapped=key in mapped, **extra)


def application(folder, tables):
    validated = defaultdict(list)
    validate_cell(folder, validated)
    receipt, = validated["receipts"]
    end, = [r for r in validated["guest"] if r["chain_end"]]
    result = json.loads((folder / "result.json").read_bytes())
    check(not any(result["service_cleanup"][k] for k in
                  ("errors", "mounts", "processes", "source_fds", "ublk", "unexpected_vms")),
          "resources remain")
    app = receipt["app"]
    tables["receipts"].append(dict(receipt, chain_missed=end["missed"], chain_reuse=end["reuse"]))
    paths = [p for w in fragment(app, True)["waves"] for p in w["paths"]]
    meta, data = {}, {}
    for path in paths:
        b = path["id"]
        start = meta[path["parent"]]["cut"] if path["parent"] else 0
        meta[b], data[b], stream = archive(folder, path, result["events"], start)
        tables["streams"].append(dict(app=app, **stream))

    previous = device = None
    for cost, sample in zip(validated["cuts"], validated["targets"], strict=True):
        branch = cost["branch"]
        label = dict(app=app, branch=branch)
        cut = Cut()
        pages = cut.replay(RECORD.iter_unpack(data[branch]), meta[branch])
        check(device is None or device == cut.markers["S"][2], "changed root device")
        device = cut.markers["S"][2]
        current = result["next_io"][branch]
        tables["requests"].extend(dict(**label, **row) for row in reconcile(cut, current, previous))
        previous = current
        reads, mapped = {}, set()
        for b, m in meta.items():
            if m["parent"] == branch and m["ops"]:
                reads[b] = reread(RECORD.iter_unpack(data[b]), m, pages, mapped)
        rows, upper = summarize(cut, pages, reads, mapped)
        tables["pages"].extend(dict(**label, **row) for row in rows)
        if branch == "g1r2":
            key = pyc_page(cut, pages, [meta[b] for b in reads], reads)
            if key is not None:
                tables["targets"].append(dict(**label, **target(folder, result, branch, key,
                                              pages[key], reads, mapped, "pyc")))
        for key in upper[:1]:
            tables["targets"].append(dict(**label, **target(folder, result, branch, key,
                                          pages[key], reads, mapped, "guest_upper")))
        lengths = run_lengths(cut.files)
        check(sum(n * count for n, count in lengths.items()) == len(pages), "run denominator")
        for lo, hi in ((1, 1), (2, 15), (16, 255), (256, 4095), (4096, 2**32)):
            subset = [(n, c) for n, c in lengths.items() if lo <= n <= hi]
            tables["runs"].append(dict(**label, min_pages=lo, runs=sum(c for n, c in subset),
                                       pages=sum(n * c for n, c in subset),
                                       longest=max((n for n, c in subset), default=0)))
        fields = ("writes write_bytes write_end_bytes outside_bytes rewrites created_write_bytes "
                  "new_write_bytes truncated_write_bytes existing_write_bytes growth_bytes unknown_eof_bytes "
                  "invalidated_pages invalidated_bytes unlinked_pages unlinked_bytes unknown_pages "
                  "unknown_bytes shared_events direct_bytes range_mismatches unmatched_bytes scan_ns").split()
        costs = ("freeze_ns handoff_ns ram_scan_ns ram_export_ns ram_publish_ns create_ms "
                 "exit_ms ram_bytes writeback_bytes installed_pages").split()
        tables["cuts"].append(dict(**label, S=cut.cut, E=cut.end, Z=meta[branch]["cut"],
                                   **{k: cut.stats[k] for k in fields}, **{k: cost[k] for k in costs},
                                   sample_installed=sample["sampled_installed"], sample_ram=sample["target_bytes"]))
        del cut, pages


def report(root, dest):
    tables = defaultdict(list)
    for app in ("django", "ruff"):
        folder = root / "ownership" / app / "W"
        if folder.exists():
            application(folder, tables)
    check(len({(r["build"], r["kernel_sha256"]) for r in tables["receipts"]}) == 1
          and len({s["module_sha256"] for s in tables["streams"]}) == 1, "missing or mixed build")
    dest.mkdir(mode=0o755)
    for name, rows in tables.items():
        dump(dest / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report(args.batch, args.output)
