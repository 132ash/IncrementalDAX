"""Reconcile ext4 insertions, immutable-source accesses and host PFN agreement."""
from collections import Counter, defaultdict
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys

from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.workloads.runner.backends import (
    CLEAR_BUILD, DAX_RA_BUILD, DAX_SCAN_BUILD, NATIVE_RA_BUILD, TAIL_READ_PARENTS, SHARED_READS_BUILD, SHARED_READ_BUILDS,
)
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import check

from .guest import CHANGE, FILES
from .run import GUEST, SWITCHES


def measure(out, build):
    def load(name):
        return json.loads((out / (name + ".json")).read_bytes())

    proof, graph, receipt = map(load, ("verified", "graph", "receipt"))
    check(proof["kernel"] == build and proof["build"] == receipt["build_id"]
          and proof["receipt"] == sha256((out / "receipt.json").read_bytes()).hexdigest()
          and receipt["status"] == "PASS" and receipt["service_cleanup"]["verified"]
          and receipt["switches"] == SWITCHES and graph_id(graph) == receipt["graph_id"] == graph["digest"]
          and graph["guest"] == sha256(GUEST.encode()).hexdigest(), "different guest or receipt")
    capture, = [e["dax"]["capture"] for e in receipt["events"] if e["kind"] == "SNAPSHOT"]
    bound = {(b["binding"], b["generation"]): b for b in capture["bindings"] if b["kind"] == 0}
    files = load("seed")["ops"][0]["result"]
    names = {(i, g): key for key, (i, g, _) in files.items()}
    check(len(names) == len(FILES) and {k: v[2] for k, v in files.items()} == FILES, "incorrect file set")
    src, stable = {}, set()
    for name, rows in load("sources").items():
        for index, dev, ino, off, same in rows:
            key = (dev, ino, off)
            check(key not in src and off % PAGE == 0, "duplicate or misaligned source")
            src[key] = name, index
            if same:
                stable.add((name, index))
    all_pages = {(name, i) for name, size in FILES.items() for i in range(size // PAGE)}
    hole = ("cold-hole", 0)
    check(set(src.values()) == all_pages - {hole}, "missing sealed source")

    def events(branch, actions):
        meta = load(branch)
        raw = (out / (branch + ".events")).read_bytes()
        check(meta["run_id"] == receipt["run_id"] and meta["branch"] == branch and not meta["missed"]
              and meta["module_sha256"] == graph["module"] and sha256(raw).hexdigest() == meta["sha256"]
              and (meta["end"] - meta["start"]) * RECORD.size == len(raw)
              and [op["action"] for op in meta["ops"]] == actions, "incomplete event stream")
        prev = meta["start"]
        for op in meta["ops"]:
            check(prev <= op["start"] <= op["end"] <= meta["end"], "bad action boundary")
            prev = op["end"]
            start, end = ((op[k] - meta["start"]) * RECORD.size for k in ("start", "end"))
            yield op["result"], RECORD.iter_unpack(raw[start:end])

    def insertions(rows):
        return Counter((names[i, g], page) for off, n, i, g, _, tag in rows
                       if tag == ord("+") and (i, g) in names for page in range(off, off+n))

    (_, parent), = events("seed", ["prepare()"])
    hot = {k for k in all_pages if k[0].startswith("hot-")}
    # The guest can also hand off background files. Reconcile every
    # post-cut removal and prove exact coverage of the fixture separately.
    seed = load("seed")
    cut = (seed["cut"] - seed["start"]) * RECORD.size
    removed = Counter((i, g, page) for off, n, i, g, _, tag in
                      RECORD.iter_unpack((out / "seed.events").read_bytes()[cut:])
                      if tag == ord("-") for page in range(off, off+n))
    fixture = {(names[i, g], page) for i, g, page in removed if (i, g) in names}
    check(insertions(parent) == Counter(hot) and fixture == hot
          and len(removed) == sum(removed.values()) == capture["installed_pages"],
          "unexpected parent residency or handoff count")
    reads = []
    edits = {("hot-splice", CHANGE // PAGE), ("cold-shared", CHANGE // PAGE), ("hot-pipe", 0), hole}
    for branch, extra in (("left", ["modify()", "verify(True)"]), ("right", ["verify(False)"])):
        stream = events(branch, ["read_files()", *extra])
        dest, rows = next(stream)
        rows = list(rows)
        first = dest.pop("first_bytes")
        check(0 < first < FILES["hot-pipe"] and first % PAGE == 0, "pipe capacity changed")
        requested = {k for k in all_pages if k[0] != "hot-pipe" or k[1] < first // PAGE}
        ordinary = insertions(rows)
        check(not (set(ordinary) - all_pages), "out-of-range page")
        dax, targets = set(), defaultdict(set)
        by_ino = {ino: name for name, ino in dest.items()}
        for off, n, i, g, kind, tag in rows:
            if tag == ord("+") and i in by_ino:
                targets[by_ino[i]].update(range(off, off+n))
            if tag != ord("D") or kind not in (1, 2, 3):
                continue
            b = bound[i, g]
            check(off % PAGE == n % PAGE == 0 and b["offset"] <= off < off+n <= b["offset"]+b["length"],
                  "unbound native read")
            for addr in range(off, off+n, PAGE):
                key = src.get((*b["identity"], addr-b["offset"]))
                if key is not None:
                    dax.add(key)
        check(len(dest) == 6 and all(targets[k] == set(range(FILES[k] // PAGE)) for k in dest),
              "missing private copy target")
        if build in SHARED_READ_BUILDS:
            check(not ordinary and requested - {hole} <= dax & stable, "private read or missing shared frame")
        else:
            check(("cold-large", 16384) in ordinary and ("hot-sendfile", 1) in ordinary
                  and ("cold-madvise", 1) in ordinary, "baseline did not reproduce")
        writes = Counter()
        for action, (ok, more) in zip(extra, stream, strict=True):
            check(ok is True, "content or isolation failure")
            added = insertions(more)
            if action == "modify()":
                writes.update(added)
            elif build in SHARED_READ_BUILDS:
                check(not added, "reread created private neighbours")
        if build in SHARED_READ_BUILDS:
            check(writes == (Counter(edits) if branch == "left" else Counter()), "unexpected write set")
        reads.append((requested, ordinary, dax, writes, targets))
    check(reads[0][:3] == reads[1][:3] and reads[0][4] == reads[1][4], "different read outcomes")
    requested, ordinary, dax, writes, targets = reads[0]
    for name in sorted(FILES):
        pages = {k for k in requested if k[0] == name}
        yield (build, name, len(pages), sum(n for k, n in ordinary.items() if k[0] == name),
               len(pages & dax), len(pages & dax & stable), len(targets[name]),
               sum(n for k, n in writes.items() if k[0] == name))


def compare(base, candidate, scan=None):
    guest = json.loads((candidate / "verified.json").read_bytes())["kernel"]
    check(guest in (SHARED_READS_BUILD, NATIVE_RA_BUILD, *TAIL_READ_PARENTS, DAX_RA_BUILD), "expected a shared reader")
    reference = {SHARED_READS_BUILD: CLEAR_BUILD, **TAIL_READ_PARENTS}.get(guest, SHARED_READS_BUILD)
    rows = list(measure(base, reference)) + list(measure(candidate, guest))
    check((base / "graph.json").read_bytes() == (candidate / "graph.json").read_bytes(), "graph drift")
    if scan:
        check(guest == DAX_RA_BUILD and (candidate / "graph.json").read_bytes() ==
              (scan / "graph.json").read_bytes(), "different scan graph")
        rows.extend(measure(scan, DAX_SCAN_BUILD))
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("guest", "file", "requested", "source_insertions", "native", "same_frame",
                     "destination_pages", "writer_insertions"))
    writer.writerows(rows)


if __name__ == "__main__":
    compare(*map(Path, sys.argv[1:]))
