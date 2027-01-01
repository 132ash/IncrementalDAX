"""Recheck two planarity function diagnostics, including the omitted middle of one stream."""
import json
from pathlib import Path
import re

from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.vm.guest_shell import Capture

GRAPH = "7942c4e38e7f8e2f3a57788c768e787272575c6d7b44e7a7cfadc1b591626085"
REVISED = "0ba80208852a6d55f7b70c13421308151853014fa86e0c1e77461f89311ded77"
READER = "cython-planarity-functions-v1"
DIGEST = "011bf78f9cce2d69c13dc0be2a0c7136c120f292af1446702b7686bdf9167885"
LIMIT = 24576
FULL = 29191
LONG = "bfa712af181ee9f7b3f897a477d27c6f3f35a2a589aeb5c8ec92511ddfc7f781"
FUNCTION = re.compile(r"<function (networkx_graph|is_planar) at (0x[0-9a-f]{12})>")
SUMMARY = "2a8f84b177cbf61c144a624f879b987cd8f9ca8f25bc9d92b8e2f121e1ffbadb"
COMMAND = "6e9f1e28dc83268d9c6ef6e7eee43cfdac93ad4e41490ea0ba3ee068ae2c7a12"
PASSED = re.compile(r"(?m)^(2:)?18 passed in ([0-9]+\.[0-9]{2})s$")


def receipt():
    return canonical(dict(graph=REVISED, command=COMMAND, feedback=SUMMARY,
                          pattern=identity(PASSED.pattern), duration="1.02")) + b"\n"


def test_log(op, view):
    check(op["kind"] == "TOOL" and identity(op["command"]) == COMMAND and op["expected"] == SUMMARY
          and not view["stdout_truncated"] and "stdout_sha256" not in view, "different pytest log")
    matches = PASSED.findall(view["stdout"])
    check(len(matches) == 2 and matches == [("2:", matches[0][1]), ("", matches[0][1])],
          "inconsistent numbered pytest summary")
    out = dict(view, stdout=PASSED.sub(r"\g<1>18 passed in 1.02s", view["stdout"]))
    check(identity(out) == SUMMARY, "changed pytest log")
    return out


def applies(graph):
    return graph.get("task") == "cython" and graph.get("digest") in (GRAPH, REVISED) and graph.get("digests_only") is True


def load(base, graph):
    check(applies(graph) and graph["limits"]["feedback_policy"]["capture_bytes"] == LIMIT,
          "different Cython replay")
    raw = (base / "functions.json").read_bytes()
    data = json.loads(raw)
    check(identity(data) == DIGEST and raw == canonical(data) + b"\n", "different function references")
    return dict(digest=DIGEST, functions=data)


def restore(op, view, record):
    check(op["kind"] == "TOOL" and identity(op["command"]) == record["command"]
          and not view["stdout_truncated"] and "stdout_sha256" not in view and "stdout_bytes" not in view,
          "different or incomplete planarity diagnostic")
    text = view["stdout"]
    matches = list(FUNCTION.finditer(text))
    check([m[1] for m in matches] == ["networkx_graph", "is_planar"] and matches[0][2] != matches[1][2],
          "different planarity functions")
    for match, value in reversed(list(zip(matches, record["values"], strict=True))):
        text = text[:match.start(2)] + value + text[match.end(2):]
    out = dict(view, stdout=text)
    if op["expected"] == LONG:
        # Recreate the original bounded capture only after hashing every byte.
        capture = Capture(LIMIT, digest=True)
        capture.append(text.encode())
        check(capture.length == FULL, "different planarity stream length")
        out.update(capture.fields("stdout"))
    check(identity(out) == op["expected"], "changed planarity output")
    return out


def compile_reader(base):
    from evaluation.workloads.runner.run import read_graph, read_trajectory
    graph = read_graph(base / "frozen/cython-rollout-bpo.json")
    trace = read_trajectory(base / "upstream/sample/cython-rollout-bpo/trajectory.json")
    check(applies(graph) and graph["sample_digest"] == trace["digest"], "different Cython source")
    data = {}
    for wave in trace["waves"]:
        for path in wave["paths"]:
            for op in path["ops"]:
                if op["kind"] != "TOOL":
                    continue
                view = op["feedback"]
                values = [m[2] for m in FUNCTION.finditer(view["stdout"])]
                if values:
                    check(identity(view) == op["expected"], "changed source capture")
                    data[op["expected"]] = dict(command=identity(op["command"]), values=values)
    check(identity(data) == DIGEST, "different source functions")
    with (base / "functions.json").open("xb") as stream:
        stream.write(canonical(data) + b"\n")


if __name__ == "__main__":
    import os
    import sys
    from evaluation.workloads.runner.run import API_KEYS
    check(not any(os.getenv(k) for k in API_KEYS), "remove model credentials before offline compilation")
    os.umask(0o077)
    compile_reader(Path(sys.argv[1]).resolve(strict=True))
