"""Split PDF.js wall time at the first sibling fork, without summing parallel paths."""
import csv
from hashlib import sha256
import json
import sys

from evaluation.workloads.common.graphs import corpus
from evaluation.workloads.common.replay import asi, asi_summary


def split(result):
    events = result["events"]
    if result["wait"] != "zero" or any(e["kind"] == "WAIT" for e in events):
        raise ValueError("expected zero model wait and no WAIT events")
    start = {e["branch_id"]: e["start_ns"] for e in events
             if e["kind"] == "FORK" and e["branch_id"].startswith("b")}
    if set(start) != {"b0p0", "b0p1", "b1p0", "b1p1"}:
        raise ValueError("expected four siblings on two snapshots")
    cut = min(start.values())
    stop = result["elapsed_ns"]
    results = []
    for path in ("trunk", *sorted(start)):
        segment = [e for e in events if (e.get("branch_id", "").startswith("trunk") if path == "trunk"
                                          else e.get("branch_id") == path) and e["kind"] in ("TOOL", "VERIFY")]
        verify, = [e for e in segment if e["kind"] == "VERIFY"]
        tools = [e for e in segment if e["kind"] == "TOOL"]
        if not (start.get(path, 0) <= min(e["start_ns"] for e in tools)
                and max(e["end_ns"] for e in tools) <= verify["start_ns"] < verify["end_ns"]
                <= (cut if path == "trunk" else stop)):
            raise ValueError("operation outside its phase")
        results.append(dict(path=path, tools=len(tools), tool_s=sum(e["elapsed_ns"] for e in tools)/1e9,
                            verify_s=verify["elapsed_ns"]/1e9, verify_finish_s=verify["end_ns"]/1e9,
                            phase_s=(cut if path == "trunk" else stop-cut)/1e9))
    return results


def report():
    pair, upstream = corpus.origins("pdf")
    for row in asi_summary.observations(asi_summary.E2E / "pdf"):
        variant = row["variant"]
        base = upstream if variant == "A" else pair
        graph, previous = asi.locked(base)
        folder = asi.folder(previous or base, graph.stem, variant)
        raw = (folder / "result.json").read_bytes()
        r = json.loads(raw)
        if (sha256(raw).hexdigest() != row["result_sha256"] or r["status"] != "PASS"
                or r["graph_id"] != row["digest"]):
            raise ValueError("different result or graph")
        for part in split(r):
            yield dict(variant=variant, **{k: round(v, 6) if isinstance(v, float) else v
                                          for k, v in part.items()})


if __name__ == "__main__":
    data = list(report())
    table = csv.DictWriter(sys.stdout, fieldnames=list(data[0]), lineterminator="\n")
    table.writeheader()
    table.writerows(data)
