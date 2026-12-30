"""Freeze a reviewable graph from independent offline execution, never from a C receipt."""
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from evaluation.workloads.tasks.xarray.legacy import PROBES, SOURCE, skeleton
from evaluation.workloads.runner.engine import LIMIT, observable, validate
from evaluation.workloads.runner.events import canonical, check, identity


def reference(folder):
    source = json.loads((SOURCE / "agent-sampling.json").read_bytes())
    original = {s["segment"] + f"/{i:03}": a for s in source["segments"]
                for i, a in enumerate(s["actions"], 1)}
    shell = sha256(json.dumps(["/testbed", False, False, True]).encode()).hexdigest()
    graph = skeleton()
    tests, diffs = {}, {}
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name = path["id"]
            rows = (folder / (name + ".jsonl")).read_bytes().splitlines()
            for op, line in zip(path["ops"], rows, strict=True):
                row = json.loads(line)
                key = row.pop("key")
                status = row["exit_code"]
                check(key == op.get("action", name + "/diff"), "misordered reference")
                if op["kind"] == "ARTIFACT":
                    check(not status and row["stdout"].startswith("diff --git ") and not row["stderr"],
                          "missing final patch")
                    diffs[name] = sha256(row["stdout"].encode()).hexdigest()
                    row["stdout"] = diffs[name] + "  -\n"
                else:
                    old = original.pop(key)
                    # GNU find walks /proc. The Docker replay can exit 1 with identical output.
                    # Pin the original sample status, strictly check it on every VM replay.
                    if key == "trace_index_state/001":
                        check(status in (0, 1) and old["exit_code"] == 0
                              and row["stdout"] == old["output"] and not row["stderr"], "find feedback")
                        row["exit_code"] = status = old["exit_code"]
                    check(status == old["exit_code"], "unexpected exit at " + key)
                    if " -m pytest " in old["command"]:
                        def verdict(text):
                            summary = text.strip().splitlines()[-1]
                            counts, = re.findall(r"^(.+ (?:passed|failed|deselected|warnings?)) in [0-9.]+s$", summary)
                            return counts
                        tests[key] = verdict(row["stdout"])
                        check(tests[key] == verdict(old["output"]), "different pytest result")
                check(all(len(row[k].encode()) <= LIMIT for k in ("stdout", "stderr")), "truncated oracle")
                row.update(timed_out=False, shell_state_id=shell, stdout_truncated=False, stderr_truncated=False)
                op.update(expected=identity(observable(row)), status=status)
                if key in PROBES:
                    normal, other = PROBES[key]
                    check(normal == status, "reference status")
                    op["alternate"] = dict(status=other, expected=identity(observable(dict(row, exit_code=other))))
    check(not original and len(diffs) == 7 and len(tests) == 22, "incomplete reference")
    graph["digest"] = identity(graph)
    validate(graph)
    return graph, dict(tests=tests, patches=diffs)


if __name__ == "__main__":
    graph, review = reference(Path(sys.argv[1]))
    out = Path(sys.argv[2])
    out.mkdir(exist_ok=False)
    for filename, record in (("xarray-bpo", graph), ("xarray.input", graph["input"]), ("review", review)):
        (out / (filename + ".json")).write_bytes(canonical(record) + b"\n")
    print(graph["digest"])
