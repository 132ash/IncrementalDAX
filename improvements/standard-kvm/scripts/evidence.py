"""Verify the stock L1 and independent bare-metal screens from private files."""
from collections import Counter, defaultdict

from . import after, report
from .verify import check, common, diag, load, location, sha


def nested(root, lock, tables):
    d = root / "l1"
    probe = load(d / "probe.json")
    check(probe["kernel"] == "6.19.9-stock-l1" and probe["boot"] != lock["boot"]
          and probe["boot"] == (d / "final-boot").read_text().strip()
          and probe["api"] == 12 and probe["ept"] == "Y" and probe["readonly"] and probe["prefault"]
          and probe["probe_errno"] == 25 and probe["ublk"] and {"cpu", "io", "memory"} <= set(probe["controllers"])
          and not (d / "remaining").read_bytes() and not (d / "modules").read_bytes()
          and (d / "exit").read_text().strip() == "0" and sha(d / "config") == sha(root / "meta/stock.config"),
          "invalid nested guest or resources left")
    cell = d / "receipts"
    guest = dict(lock, boot=probe["boot"])
    report.io_diag(tables, cell, cell, "prepare", "off", guest, "prepare", 1)
    for name, label, phase, count in (("file-io", "gate", "gate", 7), ("ref1", "ref1", "ept", 8)):
        folder = cell / "files" / label
        result = load(folder / "result.json")
        report.io_diag(tables, cell, folder, name, "off", guest, phase, count)
        after.readback(cell, folder, guest)
        if label == "gate":
            row = diag.gate(folder, result)
            check(row["shared"] == 1024 and not row["file_read_B"], "L1 separation")
            tables["gate"].append(dict(cell="l1", **row))
        else:
            diag.refault(folder, result, tables, dict(cell="l1"))
            check(not any(r["file_read_B"] for r in tables["reads"]), "L1 block read")


def screens(root, tables):
    lock = load(root / "initial.json")["B"]
    # The original B batch had an incomplete eviction. A clean rerun does
    # not need a second trial when the first one evicts every page.
    second = (root / "B-diag/files/ept2").exists()
    if second:
        bad = root / "B-diag/files/ept1"
        result = load(bad / "result.json")
        common(bad, result, lock, "off", trace=load(bad.parents[1] / "ept1-trace.json"), stale=True)
        _, _, pp = diag.writer_pages(bad, result, "refault")
        for path in sorted(bad.glob("*.read")):
            data = load(path)
            row = dict(cell="B-diag/ept1", order=path.stem, after=len(data["after"]))
            for phase in ("initial", "reclaimed", "reread"):
                same, diff = diag.paired_frames(pp, data[phase])
                check(not diff, "divergent failed trial")
                row[phase] = len(same)
            tables["partial"].append(row)
        check(any(row["after"] for row in tables["partial"]), "unexpected repeat of complete B trial")
    for cell in [root / "B-diag", *(p.parent for p in sorted(root.glob("*/verified.json")))]:
        if cell.name == "B-diag":
            group, key = lock, "ept2" if second else "ept1"
        else:
            group, key = load(cell / "lock.json"), "ept1"
        folder = cell / "files" / key
        held = (folder / "held.read").is_file()
        gate = (cell / "files/gate").is_dir()
        local = defaultdict(list)
        report.diagnostic_cell(cell, "off", group, local, gate=gate, held=held, ept=key)
        after.readback(cell, folder, group)
        if gate:
            after.readback(cell, cell / "files/gate", group)
        if held and group.get("candidate"):
            check(load(folder / "held.read")["bounds"]["complete"], "missing boundary checks")
        ranges = len(load(folder / "actions.json")["info"]["writer"]["sources"]["tiny"])
        for row in local["diagnostics"]:
            window = load(folder / (row["order"] + ".read"))
            sample = window[row["order"] + row["side"] + row["phase"]]
            row.update(first_ns=sample["first_ns"], elapsed_ns=sample["elapsed_ns"])
            attempts = window.get("attempts", [])
            row.update(source_runs=ranges, attempts=len(attempts) or 1,
                       first_remaining=len(attempts[0]["after"]) if attempts else 0)
        for key, rows in local.items():
            tables[key].extend(dict(cell=cell.name, **row) for row in rows)
        tables["builds"].append(dict(cell=cell.name, id=group["build"], mode=group.get("candidate","B"),
                                     order=group.get("order"), kernel=group["artifacts"]["kernel"],
                                     vmm=group["artifacts"]["firecracker"], module=group["module"]))


def prefixes(root, tables):
    first = dict(job=["B-first", "B", "first", 1], lock=load(root / "initial.json")["B"])
    notes = [load(p) for p in sorted(root.glob("*.json")) if p.stem not in ("initial","final","host")]
    jobs = [v for v in notes if "job" in v]
    if (root / "B-first").is_dir() and not (root / "B-first.json").exists():
        jobs.insert(0, first)
    for item in jobs:
        lock, job = item["lock"], item["job"]
        name, _, label, _ = job
        cell = root / name
        folder = location(cell, label)
        if not (cell / "end.json").is_file():
            continue
        local = defaultdict(list)
        report.unit(root, lock, local, job, 0)
        after.readback(cell, folder, lock)
        if local["restore"]:
            selection(folder, local["restore"])
        for key in ("restore", "readers", "ioctls"):
            tables[key].extend(dict(cell=name, **row) for row in local[key])


def advice(tables, folder, name):
    rows = [r for r in report.jsonlines(folder / "host-source.jsonl") if r["stage"] == "exit"]
    kinds = ("hints", "read", "mmap")
    for kind in kinds:
        a = Counter()
        for row in rows:
            a.update(row["advice"][kind])
        tables["advice"].append(dict(cell=name, source=kind, **a))


def selection(folder, records):
    """Use only the saved parent's ranges, never the sibling's tool trace."""
    rows = list(report.jsonlines(folder / "host-source.jsonl"))
    parent, = [r for r in rows if r["cold"] and r["stage"] == "exit"]
    if "saved_hints" not in parent:
        return
    result = load(folder / "result.json")
    cut, = [e["dax"]["capture"] for e in result["events"] if e["kind"] == "SNAPSHOT"]
    bindings = {(b["binding"], b["generation"]): b for b in cut["bindings"] if b["kind"] == 0}
    hints = parent["saved_hints"]
    check(len(hints) == parent["hints"], "parent hint count")
    for h in hints:
        b = bindings[h["index"], h["generation"]]
        check(b["offset"] <= h["offset"] and h["offset"] + h["length"] <= b["offset"] + b["length"]
              and not (h["offset"] | h["length"]) % 4096, "out of range")
    timeline = list(report.jsonlines(folder / "fork-timeline.jsonl"))
    windows = [r for r in timeline if r["event"] == "child_restore_windows"]
    check(len(windows) == len(records), "missing windows")
    for w in windows:
        check(len(hints) == w["hint_count"] and not w["window_count"], "not the same hints")
        ordered = w.get("restore_order") == "longest"
        selection = sorted(hints, key=lambda h:-h["length"]) if ordered else hints
        left, runs = 131072, []
        for h in selection:
            n = min(left,h["length"])
            runs.append(dict(h,length=n))
            left -= n
            if not left:
                break
        check(left == 0 and (not ordered or w["prefault_runs"] == runs), "different prefault coordinates")
        base = sum(h["length"] for h in runs if not bindings[h["index"], h["generation"]]["slot"])
        for row in records:
            check(row["standard"] == len(runs) and row["prefault_B"] == 131072, "restore calls")
            row.update(order="longest" if ordered else "original", base_B=base,
                       incremental_B=131072-base, longest_B=max(h["length"] for h in hints))

