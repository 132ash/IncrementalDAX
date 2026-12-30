"""Reconcile guest checks with file-aware page insertion records."""
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys

from evaluation.checkpoint.probes.stream import RECORD
from evaluation.workloads.runner.backends import (
    DAX_RA_BUILD, DAX_SCAN_BUILD, NATIVE_RA_BUILD, TAIL_READ_PARENTS, SHARED_READS_BUILD,
)
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import check
from .gaps import CASES
from .guest import SEALED, SIZE, PAGE
from .run import Gaps, Tails, Window, fixture
from .tails import TAILS


def verified_events(out, expected, window):
    def load(key):
        return json.loads((out / (key + ".json")).read_bytes())

    proof, result, graph = map(load, ("verified", "receipt", "graph"))
    check(proof["receipt"] == sha256((out / "receipt.json").read_bytes()).hexdigest()
          and proof["kernel"] == expected and proof["build"] == result["build_id"]
          and result["status"] == "PASS" and result["service_cleanup"]["verified"]
          and result["switches"] == fixture.SWITCHES and not result["effective"]["ksm"]
          and result["effective"]["durable_flush"] and graph_id(graph) == graph["digest"] == result["graph_id"]
          and graph["guest"] == sha256(window.program.encode()).hexdigest(), "wrong receipt or fixture")
    if window is Gaps:
        check(result["guest_capabilities"][0]["native_cache"]["dirty_gaps"] == "N",
              "unexpected dirty interval policy")

    def events(branch, *actions):
        meta = load(branch)
        raw = (out / (branch + ".events")).read_bytes()
        check(meta["run_id"] == result["run_id"] and meta["branch"] == branch and not meta["missed"]
              and len(raw) == (meta["end"] - meta["start"]) * RECORD.size
              and meta["module_sha256"] == graph["module"] and sha256(raw).hexdigest() == meta["sha256"],
              "missing or altered event stream")
        cursor = meta["start"]
        for op, action in zip(meta["ops"], actions, strict=True):
            check(op["action"] == action and cursor <= op["start"] <= op["end"] <= meta["end"],
                  "wrong operation or event interval")
            start, end = ((op[k] - meta["start"])*RECORD.size for k in ("start", "end"))
            yield op["result"], RECORD.iter_unpack(raw[start:end])
            cursor = op["end"]

    return events


def measure(out, expected):
    events = verified_events(out, expected, Window)
    (files, parent), = events("seed", "prepare()")
    names = {tuple(identity): name for name, identity in files.items()}
    check(set(names.values()) == set(SEALED) and not any(
        (i, g) in names and tag == ord("+") for _, _, i, g, _, tag in parent), "non-cold fixture")
    for branch in ("left", "right"):
        writer = branch == "left"
        (data, rows), = events(branch, f"inspect({writer})")
        table = names | {tuple(data["file"]): "scan"}
        rows = list(rows)
        inserted = Counter((table[i, g], page) for off, n, i, g, _, tag in rows
                           if tag == ord("+") and (i, g) in table for page in range(off, off+n))
        removed = Counter((table[i, g], page) for off, n, i, g, _, tag in rows
                          if tag == ord("-") and (i, g) in table for page in range(off, off+n))
        check(removed <= inserted and all(k == "scan" for k, page in removed),
              "removed a live or unobserved page")
        if expected == DAX_SCAN_BUILD:
            check(removed, "no completed scan page removed")
        pages = Counter(("scan", i) for i in range(8 * SIZE // PAGE))
        if writer:
            pages["mixed", 73] += 1
        check(len(table) == len(names) + 1 and inserted == pages, "unexpected private page or offset")
        check(data["reads"] > 0 and data["scan_ns"] > 0, "missing scan")
        check(all((data[name] > 0 if expected in (DAX_RA_BUILD, DAX_SCAN_BUILD) else data[name] == 0)
                  for name in SEALED), "unexpected IDAX prepare count")
        yield [expected, branch, *[data[k] for k in SEALED], inserted["mixed", 73],
               len(pages) - int(writer), sum(removed.values()), data["reads"], data["scan_ns"]]


def measure_gaps(out, expected):
    events = verified_events(out, expected, Gaps)
    (files, parent), = events("seed", "gap_seed()")
    names = {tuple(identity): name for name, identity in files.items()}
    check(set(names.values()) == set(CASES) and not any(
        (i, g) in names and tag == ord("+") for _, _, i, g, _, tag in parent), "non-cold gap fixture")
    for branch in ("left", "right"):
        writer = branch == "left"
        actions = [f"gap_{step}({writer})" for step in ("edit", "lookahead", "validate")]
        phases = []
        for passed, rows in events(branch, *actions):
            check(passed is True, "failed branch check")
            phases.append([(names[i, g], chr(tag), off, n) for off, n, i, g, _, tag in rows if (i, g) in names])
        for name in CASES:
            edits = (0, 96)[:int(name[-1])] if writer else ()
            requested = 16 if name.startswith("auto") else 0
            io = [[(tag, off, n) for f, tag, off, n in rows if f == name and tag in "RW"] for rows in phases]
            check(io == [[("W", p * PAGE, 1) for p in edits],
                         [("R", 0, requested * PAGE)] if requested else [], [("R", 0, SIZE)]],
                  "unexpected demand or edit")
            # Count distinct unmodified offsets, even if an edited page was reclaimed and reread.
            write, first, last = [{p for f, tag, off, n in rows if f == name and tag == "+"
                                   for p in range(off, off+n)} for rows in phases]
            check(write == set(edits) and (first | last) <= set(range(SIZE // PAGE)), "unexpected insertion")
            clean = first - write
            total = (first | last) - write
            gap = set(range(1, 96)) if len(edits) == 2 else set()
            check(total <= gap, "ordinary cache outside the edited interval")
            yield [expected, branch, name, len(edits), requested, len(clean),
                   len(clean - set(range(requested))), len(total - clean), len(total)]


def measure_tails(out, expected):
    events = verified_events(out, expected, Tails)
    (files, seed), = events("seed", "tail_seed()")
    names = {tuple(v): k for k, v in files.items()}
    check(len(names) == len(TAILS) and set(files) == set(TAILS), "bad tail identities")
    writes = [(names[i, g], off, n) for off, n, i, g, _, tag in seed
              if (i, g) in names and tag in b"W+"]
    check(writes == [(name, 0, size) for name, size in TAILS.items()], "non-cold tail fixture")
    for branch in ("left", "right"):
        writer = branch == "left"
        phases = []
        for passed, rows in events(branch, "tail_read()", f"tail_write({writer})"):
            check(passed is True, "tail content or EOF mismatch")
            phases.append([(names[i, g], chr(tag), off, n) for off, n, i, g, _, tag in rows
                           if (i, g) in names and tag in b"+RW"])
        for name, size in TAILS.items():
            read, edit = [[(tag, off, n) for f, tag, off, n in phase if f == name] for phase in phases]
            io = [(tag, off, n) for tag, off, n in read if tag != "+"]
            pos = 0
            for tag, off, n in io[:-1]:
                check(tag == "R" and pos == off and n > 0, "source read gap")
                pos += n
            check(pos == size and io[-1] == ("R", size-17, 17), "short or excess tail")
            check([item for item in edit if item[0] != "+"] ==
                  ([("W", size-3, 3)] if writer else []) + [("R", 0, size)], "tail write drift")
            before, after = [[(off, n) for tag, off, n in phase if tag == "+"] for phase in (read, edit)]
            tail = [(size // PAGE, 1)]
            check(before == (tail if expected == NATIVE_RA_BUILD else []) and
                  after == (tail if writer and expected in TAIL_READ_PARENTS else []), "tail cache mismatch")
            yield [expected, branch, name, size, len(before), len(after)]


def compare(before, after, scan=None, *, gaps=False, tails=False):
    check((before / "graph.json").read_bytes() == (after / "graph.json").read_bytes(), "graph drift")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    if tails:
        candidate = json.loads((after / "verified.json").read_bytes())["kernel"]
        reference = TAIL_READ_PARENTS
        check(candidate in reference, "unexpected tail build")
        rows = [*measure_tails(before, reference[candidate]), *measure_tails(after, candidate)]
        writer.writerow(["kernel", "branch", "file", "bytes", "read_insertions", "edit_insertions"])
        writer.writerows(rows)
        return
    if gaps:
        rows = [*measure_gaps(before, SHARED_READS_BUILD), *measure_gaps(after, DAX_RA_BUILD)]
        writer.writerow(["kernel", "branch", "case", "edits", "demand_pages", "clean_inserted",
                         "outside_demand", "additional_at_validation", "total_clean_inserted"])
        writer.writerows(rows)
        return
    candidate = json.loads((after / "verified.json").read_bytes())["kernel"]
    check(candidate == DAX_RA_BUILD or (candidate in (NATIVE_RA_BUILD, *TAIL_READ_PARENTS) and scan is None),
          "unmatched automatic readahead comparison")
    reference = TAIL_READ_PARENTS.get(
        candidate, SHARED_READS_BUILD)
    rows = [*measure(before, reference), *measure(after, candidate)]
    if scan:
        check((after / "graph.json").read_bytes() == (scan / "graph.json").read_bytes(), "scan graph drift")
        rows.extend(measure(scan, DAX_SCAN_BUILD))
    writer.writerow(["kernel", "branch", *[k + "_batches" for k in SEALED], "mixed_written",
                     "scan_pages", "scan_removed", "vdb_reads", "scan_ns"])
    writer.writerows(rows)


if __name__ == "__main__":
    if sys.argv[3:] == ["--tails"]:
        compare(Path(sys.argv[1]), Path(sys.argv[2]), tails=True)
    elif sys.argv[3:] == ["--gaps"]:
        compare(Path(sys.argv[1]), Path(sys.argv[2]), gaps=True)
    else:
        compare(*map(Path, sys.argv[1:]))
