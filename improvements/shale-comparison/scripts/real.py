"""Scan the four original branches archives in order, with no extraction or VM replay."""

import csv
import json
import subprocess
import sys
import tarfile
from collections import Counter
from hashlib import sha256
from pathlib import Path

import numpy as np

from evaluation.checkpoint.probes.records import ACTIONS
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph

HISTORY = Path(__file__).resolve().parents[2] / "post-fork-sharing/results/branches"


def scan(src, meta, expected):
    """A run follows a file within one command. Keep seeks, truncations and new epochs separate."""
    origin, ends, previous = {}, {}, {}
    digest = sha256()
    windows = iter((op["start"], op["end"], op["kind"]) for op in meta["ops"] if op["kind"] in ACTIONS)
    cursor = meta["start"]
    start, stop, action = next(windows, (meta["end"],) * 3)
    total = Counter()
    while block := src.read(4 << 20):
        digest.update(block)
        tags = np.frombuffer(block, dtype="<u4")[7::8]
        chosen = (
            (tags == ord("W"))
            | (tags == ord("N"))
            | (tags == ord("T"))
            | (tags == ord("X"))
            | (tags == ord("H"))
        )
        for index in np.flatnonzero(chosen).tolist():
            pos = cursor + index
            off, n, ino, gen, flags, tag = RECORD.unpack_from(block, index * RECORD.size)
            file = ino, gen
            if tag != ord("W"):
                previous.pop(file, None)
                if tag in (ord("N"), ord("T")) and not off:
                    origin[file] = "new" if tag == ord("N") else "truncated"
                    ends[file] = 0
                else:
                    origin.pop(file, None)
                    ends.pop(file, None)
                continue
            while pos >= stop:
                check(pos < meta["end"], "record outside branch")
                start, stop, action = next(windows, (meta["end"],) * 3)
            kind = origin.get(file, "unknown")
            if file in ends:
                if pos >= start and off > ends[file]:
                    total["forward_gaps"] += 1
                ends[file] = max(ends[file], off + n)
            if pos < start:
                previous.pop(file, None)
                continue
            check(not flags and 0 < n < 1 << 31, "non-buffered or failed write")
            total["writes"] += 1
            total[action.lower() + "_bytes"] += n
            total[kind + "_B"] += n
            epoch, end, length = previous.get(file, (-1, 0, 0))
            length = n + (length if epoch == start and end == off else 0)
            previous[file] = start, off + n, length
            for key, value in (("max_call_B", n), ("max_run_B", length), ("max_" + kind + "_B", length)):
                total[key] = max(total[key], value)
            total["aligned_1MiB"] += int(n == 1 << 20 and off % PAGE == 0)
            total["calls_with_full_pages"] += int((off + n) // PAGE > (off + PAGE - 1) // PAGE)
        cursor += len(tags)
    check(
        cursor == meta["end"] and digest.hexdigest() == expected["sha256"] == meta["sha256"],
        "changed stream",
    )
    check(
        all(total[k.lower() + "_bytes"] == int(expected[k.lower() + "_bytes"]) for k in ACTIONS),
        "successful bytes differ from original command windows",
    )
    return total


def analyze(root, graph, receipt, streams):
    source = root / (graph + ".tar.zst")
    check(
        receipt["graph"] == read_graph(GRAPHS / (graph + ".json"))["digest"]
        and receipt["wait"] == "recorded"
        and receipt["arm"] == "C",
        "changed graph",
    )
    summary = Counter()
    pending, seen = {}, set()
    with subprocess.Popen(["zstd", "-dc", source], stdout=subprocess.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|", bufsize=1 << 20) as archive:
            for item in archive:
                path = Path(item.name)
                if path.parent != Path("replay") / graph / "C" or not item.isfile():
                    continue
                name = path.stem
                if name == "result":
                    check(
                        sha256(archive.extractfile(item).read()).hexdigest() == receipt["result_sha256"],
                        "wrong graph result",
                    )
                    seen.add(name)
                if name not in streams:
                    continue
                row = streams[name]
                if path.suffix == ".json":
                    raw = archive.extractfile(item).read()
                    check(sha256(raw).hexdigest() == row["metadata_sha256"], "wrong branch")
                    meta = pending[name] = json.loads(raw)
                    check(
                        meta["branch"] == name
                        and not meta["missed"]
                        and row["range_mismatches"] == "0"
                        and row["unpaired"] == "0",
                        "incomplete archive",
                    )
                if path.suffix == ".events":
                    check(name not in seen, "repeated branch")
                    counts = scan(archive.extractfile(item), pending.pop(name), row)
                    seen.add(name)
                    for k, v in counts.items():
                        summary[k] = max(summary[k], v) if k.startswith("max_") else summary[k] + v
        proc.stdout.read()
        check(proc.wait() == 0, "archive read error")
    check(not pending and seen == set(streams) | {"result"}, "missing branch")
    return dict(
        graph=graph,
        digest=receipt["graph"],
        paths=len(streams),
        saves=int(receipt["saves"]),
        pruned=sum(v["decision"] == "prune" for v in streams.values()),
        **{
            k: summary[k]
            for k in (
                "writes",
                "tool_bytes",
                "score_bytes",
                "verify_bytes",
                "artifact_bytes",
                "new_B",
                "truncated_B",
                "unknown_B",
                "forward_gaps",
                "aligned_1MiB",
                "calls_with_full_pages",
                "max_call_B",
                "max_run_B",
                "max_new_B",
                "max_truncated_B",
                "max_unknown_B",
            )
        },
    )


def main(root, out):
    with (HISTORY / "streams.csv").open() as f:
        rows = list(csv.DictReader(f))
    with (HISTORY / "receipts.csv").open() as f:
        data = []
        for r in csv.DictReader(f):
            g = r["graph_name"]
            data.append(analyze(root, g, r, {v["branch"]: v for v in rows if v["graph_name"] == g}))
            print(g, data[-1]["max_run_B"], flush=True)
    with out.open("x") as f:
        w = csv.DictWriter(f, fieldnames=list(data[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(data)


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
