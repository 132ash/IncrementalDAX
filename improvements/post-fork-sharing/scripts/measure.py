"""Reconcile saved roots only. Public output contains no page IDs or fingerprints."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump, metrics, verify_events
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.source_ranges import offsets
from evaluation.workloads.runner.vm.dax_evidence import validate_dax

PAGE = 4096
WIDTH = sha256().digest_size
ZERO = sha256(bytes(PAGE)).digest()


def verified(path, digest):
    data = path.read_bytes()
    check(sha256(data).hexdigest() == digest, "changed observation: " + path.name)
    return data


def keys(root):
    return {(*s["identity"], s["generation"]) for s in root["sources"][1:] if s}


def mapped(trace, root, parent, physical=None):
    """Reassemble eight consecutive sectors or reject the entire diagnosis."""
    fresh = keys(root) - parent
    check(len(fresh) == 1 and keys(root) >= parent, "expected an append without relocation")
    table, written, visitors = {}, set(), {}
    pending = initial = None

    def visitor(slot, raw, new):
        def record(lba, offset, count):
            nonlocal pending
            check(pending == (slot, lba, offset) if pending else lba % 8 == offset % 8 == 0,
                  "split or unaligned page")
            for i in range(-lba % 8, count, 8):
                block = (lba + i) // 8
                start = (offset + i) // 8 * WIDTH
                table[block] = raw[start:start + WIDTH]
                if new:
                    written.add(block)
                    if physical is not None:
                        physical[block] = (offset + i) // 8
            pending = (slot, lba + count, offset + count) if (lba + count) % 8 else None
        return record

    for slot, source in enumerate(root["sources"]):
        if not source:
            continue
        fp = source["fingerprints"]
        check(Path(fp["file"]).name == fp["file"], "unexpected digest path")
        raw = verified(trace / fp["file"], fp["sha256"])
        check(len(raw) * PAGE == source["bytes"] * WIDTH, "wrong fingerprint count")
        if slot == 0 and not parent:
            initial = {raw[i:i+WIDTH] for i in range(0, len(raw), WIDTH)}
        new = (*source["identity"], source["generation"]) in fresh
        visitors[slot] = visitor(slot, raw, new)
    masks = offsets(root, trace, visitors=visitors)
    check(not pending and len(table) * 8 == sum(root["source_sectors"]) and
          sum(m.bit_count() for m in masks.values()) == sum(root["source_sectors"][1:]),
          "partial or aliased mapping")
    return table, written, initial


def allocation(layout):
    """An uninitialized group or a block outside ext4 carries no allocation proof."""
    bitmaps = [bytes.fromhex(g) if g else None for g in layout["groups"]]

    def allocated(block):
        if 0 <= block < layout["blocks"]:
            group, pos = divmod(block, layout["per_group"])
            if (bitmap := bitmaps[group]) is not None:
                return bool(bitmap[pos // 8] & (1 << (pos % 8)))
    return allocated


def files(layout, tails, table, written, visit=None):
    """Yield size-aware file IDs and newly mapped full pages. Include sparse zeroes."""
    allocated = allocation(layout)
    end = 0
    claimed = set()
    for ino, gen, size, spans in layout["files"]:
        count, rem = divmod(size, PAGE)
        tail = b""
        if count and rem:
            tail = tails[end:end+WIDTH]
            end += WIDTH
        pages = {}
        for start, length, block in spans:
            for j in range(min(length, count - start)):
                b = block + j
                check(allocated(b), "unallocated file extent")
                check(start + j not in pages, "overlapping extent")
                pages[start + j] = b
        changed = {b for b in pages.values() if b in written}
        if changed or (count and visit is not None):
            check(not claimed.intersection(changed), "duplicate extent owner")
            claimed.update(changed)
            content = sha256(size.to_bytes(8, "little"))
            for i in range(count):
                content.update(table.get(pages.get(i), ZERO))
            content.update(tail)
            file_id = content.digest()
            if visit is not None:
                visit((ino, gen), file_id, pages, changed)
            if changed:
                yield file_id, changed
    check(end == len(tails), "wrong tail count")


def split(items, table, parent, history):
    """First collapse copies within the branch, then remove old content."""
    by_file = defaultdict(set)
    locations = {}
    seen, old = set(), set()
    total = zero = 0
    for file_id, blocks in items:
        for block in blocks:
            total += 1
            digest = table[block]
            if digest == ZERO:
                zero += 1
                continue
            seen.add(digest)
            if digest in history:
                old.add(digest)
            else:
                by_file[file_id].add(digest)
                locations[block] = digest
    return dict(full=total, zero=zero, nonzero=total-zero, local=total-zero-len(seen),
                old=len(old), earlier_only=len(old - parent), novel=len(seen)-len(old)), by_file, locations


def connected(branches):
    """After local collapse, connect branches with an identical file for each page."""
    files_by_branch = defaultdict(list)
    for i, branch in enumerate(branches):
        for f, pages in branch.items():
            files_by_branch[f].append((i, pages))
    components = defaultdict(list)
    for entries in files_by_branch.values():
        members = defaultdict(int)
        for i, pages in entries:
            for page in pages:
                members[page] |= 1 << i
        for page, mask in members.items():
            # A branch can hold a page in several files. Join every connected
            # component before attributing the remaining copies to page matching.
            groups = components[page]
            for j in range(len(groups) - 1, -1, -1):
                if groups[j] & mask:
                    mask |= groups.pop(j)
            groups.append(mask)
    return components


def compare(branches, locations):
    components = connected(branches)
    partial = sum(len(g) - 1 for g in components.values())
    whole = sum(m.bit_count() - 1 for g in components.values() for m in g)
    # For a pair, give same-LBA matching credit if *any* occurrence is aligned.
    moved = None
    if len(locations) == 2:
        left, right = locations
        same = {h for b, h in left.items() if right.get(b) == h}
        moved = sum(len(g) == 2 and page not in same for page, g in components.items())
    return dict(whole=whole, partial=partial, different_lba=moved, cross=whole + partial,
                keep=len(components))


def analyze(graph, trace, waves, captures, detail=None):
    held, outputs, groups = {}, [], []
    for i, (wave, record) in enumerate(zip(graph["waves"], waves, strict=True)):
        paths = [p for p in wave["paths"] if p["save"]]
        check(record["graph"] == graph["digest"] and
              {p["id"] for p in paths} == record["saved"].keys(), "wrong graph or saves")
        branches, rows, locations, independent = [], [], [], set()
        for path in paths:
            name, parent = path["id"], path.get("parent")
            root, cap = record["saved"][name], captures[name]
            check(cap["generation"] == root["generation"] and cap["compaction"] is None and
                  cap["payload_copy_bytes"] == 0 and cap["handoff_enabled"] and
                  [(j, s["identity"], s["bytes"], root["source_sectors"][j] * 512)
                   for j, s in enumerate(root["sources"]) if s] ==
                  [(s["slot"], s["identity"], s["bytes"], s["live_bytes"]) for s in cap["sources"]],
                  "wrong binding or relocation")
            prior, previous, history = held[parent] if parent else (set(), None, None)
            current = keys(root) - prior
            check(not current & independent, "shared new source")
            independent.update(current)
            physical = {} if detail else None
            table, written, initial = mapped(trace, root, prior, physical)
            layout = json.loads(verified(trace / (name + ".ext4"), root["ext4_sha256"]))
            tails = verified(trace / (name + ".tails"), root["tails_sha256"])
            if not parent:
                previous = history = initial
            visit = detail(path, current, table, history, physical, layout) if detail else None
            items = files(layout, tails, table, written, visit)
            stats, by_file, blocks = split(items, table, previous, history)
            live = set(table.values())
            held[name] = keys(root), live, live | history
            branches.append(by_file)
            locations.append(blocks)
            rows.append(dict(wave=i, branch=name, parent=parent or "",
                             installed=cap["incremental_installed_pages"], mapped=len(written),
                             outside=len(written)-stats["full"], **stats))
            del table, written, initial, visit, physical
        outputs.extend(rows)
        if len(rows) >= 2:
            parents = {r["parent"] for r in rows}
            kind = "initial" if parents == {""} else "siblings" if len(parents) == 1 else "different"
            counts = {k: sum(r[k] for r in rows)
                      for k in ("nonzero", "local", "old", "earlier_only", "novel")}
            extra = compare(branches, locations)
            check(counts["novel"] == extra["cross"] + extra["keep"], "page balance")
            groups.append(dict(wave=i, kind=kind, branches=" ".join(r["branch"] for r in rows),
                               paths=len(wave["paths"]), saved=len(rows), **counts, **extra))
        for name in wave["release"]:
            del held[name]
        check(sorted(held) == record["held"], "unexpected root lifetime")
    return outputs, groups


def run(batch, label, detail=None):
    graph = read_graph(GRAPHS / (label + ".json"))
    folder = batch / "replay" / label / "C"
    trace = folder / "source-trace"
    raw = (folder / "result.json").read_bytes()
    result = json.loads(raw)
    verify_events(graph, result)
    check_policy(result, "C")
    validate_audit(result, json.loads((folder / "ram-verified.json").read_bytes()))
    validate_dax(result["events"], result["backend"], fair=True)
    m = metrics(result)
    check(m["graph"] == graph["digest"] and m["cap_gib"] == CAPS[label] and m["arm"] == "C"
          and m["wait"] == "recorded" and not m["reclaim"] and not result["switches"]
          and result["source_trace"] and list(readbacks(result)), "not reference C")
    for event in result["events"]:
        for field in ("guest_capabilities", "exit_guest_capabilities"):
            cache = event.get(field, {}).get("native_cache")
            if cache:
                check(cache["count_writes"] == cache["discard_handoff"] == "N" and
                      cache["handoff_mode"] == cache["discard_sample"] == "0", "unexpected treatment")
    captures = {e["branch_id"]: e["dax"]["capture"] for e in result["events"] if e["kind"] == "SNAPSHOT"}
    manifest = (trace / "waves.jsonl").read_bytes()
    rows, groups = analyze(graph, trace, map(json.loads, manifest.splitlines()), captures, detail)
    receipt = {k: m[k] for k in ("graph", "build", "arm", "cap_gib", "wait", "calls", "ends",
                                  "passed", "distinct_patches", "saves")}
    nodes = sha256()
    for path in sorted(trace.glob("*.nodes")):
        nodes.update(path.name.encode())
        nodes.update(sha256(path.read_bytes()).digest())
    receipt.update(result_sha256=sha256(raw).hexdigest(), trace_sha256=sha256(manifest).hexdigest(),
                   nodes_sha256=nodes.hexdigest())
    return dict(receipts=[receipt], roots=rows, comparisons=groups)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    results = defaultdict(list)
    for label in ("ruff-patr-long", "django-patr"):
        for table, rows in run(args.batch, label).items():
            results[table].extend(dict(graph_name=label, **r) for r in rows)
    args.output.mkdir(exist_ok=False)
    for table, rows in results.items():
        dump(args.output / (table + ".csv"), rows)
