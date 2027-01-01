"""Read the reviewed Cython probes without changing commands, capture limits or ancestry."""
import json
import re
from functools import lru_cache

from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.vm.guest_shell import Capture
from . import functions

READER = "cython-extension-probes-v1"
DIGEST = "2084a1de268b43bfc6b916de5c88cf079d36b83feb9cc7f62a7bb275f24ec570"
PATR = "681d51e6943a10497420b8820ef8e5297b8f8bbac55655963d9c769306019399"
INSPECTION = dict(
    branch="g1p2", operation=2,
    command_sha256="8c30be349ca9afc206bb22b97732c1fc3606dcc5eded1c1961cb2257e1036d93",
    op_sha256="5faade8fff771d2fe9c5fefc45747265b18d593efcd0153120a35b7fc4f1fdf0",
    observations=[
        dict(status=0, feedback="6b8f0ee3d2084eef44607c3f3fae9fd55070a67c9ffd55cbdfb8f2222d85d268"),
        dict(status=141, feedback="7d540e08a7ae8b5b05c68f920f1ce7e0d233c061cb6cf1faa70420b166439030"),
    ],
)
REGISTRATION = "82dbe338dabba22ac4af967cb65266058eeebd067b05aac56b0ca18009aff3d5"
TREE = "59ed3f22cdafdd783c30a7912c6edd2dbf25e37c7bb3a79fcf865c6875271e05"
_OCTREE = re.compile(
    r"\rRun 0 of 2, 100 points remain\n(?:\rRun 1 of 2, ([1-9]\d{0,2}) points remain\n)?"
    r"\nReduced to ([1-9]\d{0,2}) points\nOK trefoil octree_simplify \((\d+), 3\)\n"
)
_SAMPLE = ("\rRun 0 of 2, 100 points remain\n\rRun 1 of 2, 86 points remain\n"
           "\nReduced to 28 points\nOK trefoil octree_simplify (28, 3)\n")
_DURATION = re.compile(r"(?m)^(?:(?: +\d+\t)|\d+:)?(?:2 errors|1 failed, 17 passed|18 passed) in (\d+\.\d\d)s$")
_LINK = re.compile(r"<pyknotid\.spacecurves\.link\.Link object at (0x[0-9a-f]{12})>")
_PGRAPH = re.compile(r"<planarity\.classic\.planarity\.PGraph object at (0x[0-9a-f]{12})>")
_LOADER = re.compile(r"<_frozen_importlib_external\.SourceFileLoader object at (0x[0-9a-f]{12})>")
_NETWORKX = re.compile(r"<function networkx_graph at (0x[0-9a-f]{12})>")
_FUNCTION = re.compile(r"(?m)^### <function (?:networkx_graph|pgraph_graph) at (0x[0-9a-f]{12})>$")
_UNPACK = re.compile(r"/app/planarity06\.([a-zA-Z0-9]{6})/planarity-0\.6/")
_WHEEL = re.compile(r"(?m)Created wheel for (?:pyknotid|planarity): filename=[^ ]+\.whl size=\d+ sha256=([a-f0-9]{64})$")
_CACHE = re.compile(r"/tmp/pip-ephem-wheel-cache-([a-z0-9_]{8})/wheels/")


def applies(graph):
    return (graph.get("task") == "cython" and graph.get("strategy") == "rollout-patr"
            and graph.get("registration_digest") == REGISTRATION and graph.get("continued_from") == functions.REVISED)


@lru_cache(maxsize=1)
def tree_probes():
    # These references also accompany verification, before the frozen graph exists.
    from evaluation.workloads.common.graphs.corpus import execution
    base = execution("cython")
    data = json.loads((base / "tree-probes.json").read_bytes())
    check(identity(data) == TREE, "different TVCache references")
    return dict(digest=TREE, probes=data)


def selected(graph, op):
    return applies(graph) or (graph.get("strategy") == "rollout-tvcache"
            and graph.get("registration_digest") == REGISTRATION and graph.get("continued_from") == functions.REVISED
            and op.get("kind") == "TOOL" and op.get("expected") in tree_probes()["probes"])


def load(base, graph):
    check(applies(graph) and graph["limits"]["feedback_policy"]["capture_bytes"] == functions.LIMIT,
          "unexpected Cython capture")
    data = json.loads((base / "probes.json").read_bytes())
    check(identity(data) == DIGEST, "different Cython probe references")
    return dict(digest=DIGEST, probes=data)


def _replace(text, pattern, values):
    matches = list(pattern.finditer(text))
    check(len(matches) == len(values), "different number of fields in diagnostic")
    for match, value in reversed(list(zip(matches, values))):
        text = text[:match.start(1)] + value + text[match.end(1):]
    return text


def octree(text):
    match, = _OCTREE.finditer(text)
    # The library prints the second progress line only when >30 points remain.
    check((not match[1] or 30 < int(match[1]) <= 100)
          and 3 <= int(match[2]) <= 100 and match[2] == match[3], "inconsistent trefoil simplification")
    return text[:match.start()] + _SAMPLE + text[match.end():]


def _capture(data):
    stream = Capture(functions.LIMIT, digest=True)
    stream.append(data)
    return stream.fields("stdout")


def restore(op, view, runtime=None):
    key = op["expected"]
    if runtime is None:
        runtime = tree_probes()
        check(key in runtime["probes"], "missing TVCache references")
    else:
        check(runtime["digest"] == DIGEST, "missing Cython references")
    if key not in runtime["probes"]:
        return view
    ref = runtime["probes"][key]
    check(op["kind"] == "TOOL" and identity(op["command"]) == ref["command"]
          and view["stdout_truncated"] == ("middle" in ref), "different Cython probe")
    text = view["stdout"]
    if "middle" in ref:
        # The engineering capture supplied the gap. Prove it by the original
        # and replayed full-stream hashes, including every byte at the seam.
        raw = text.encode()
        half = functions.LIMIT // 2
        data = raw[:half] + ref["middle"].encode() + raw[half:]
        check(dict(view, **_capture(data)) == view, "different omitted bytes")
        text = data.decode()
    kind = ref["kind"]
    if kind == "diagnostic":
        if len(ref.get("times", [])) > 1 and len(set(ref["times"])) == 1:
            check(len(set(_DURATION.findall(text))) == 1, "inconsistent repeated test summary")
        if "planarity" in ref:
            text = re.sub(r"(planarity-0\.6-cp313-cp313-linux_x86_64\.whl size=)4711\d\d(?= sha256=)",
                          lambda m: m[1] + str(ref["planarity"]), text)
        for label, pattern in (("hashes", _WHEEL), ("temps", _CACHE), ("times", _DURATION),
                               ("loaders", _LOADER), ("func", _NETWORKX), ("link", _LINK),
                               ("pgraph", _PGRAPH)):
            if label in ref:
                text = _replace(text, pattern, ref[label])
    elif kind == "build":
        # The installed pyknotid files agree byte for byte. planarity also
        # embeds random pip paths in ELF debug records, affecting ZIP length.
        if len(ref["hashes"]) == 2:
            text = re.sub(r"(planarity-1\.0\.0-cp313-cp313-linux_x86_64\.whl size=)19605\d\d(?= sha256=)",
                          r"\g<1>1960579", text)
        text = _replace(text, _WHEEL, ref["hashes"])
        text = _replace(text, _CACHE, ref["temps"])
    elif kind == "duration":
        text = _replace(text, _DURATION, ref["times"])
    elif kind == "functions":
        check(len(set(_FUNCTION.findall(text))) == 2, "aliased planarity functions")
        text = _replace(text, _FUNCTION, ref["values"])
    elif kind == "octree":
        text = octree(text)
    elif kind == "unpack":
        check(len(set(_UNPACK.findall(text))) == 1, "mixed extraction directories")
        text = _replace(text, _UNPACK, ["0cX0lA"] * 5)
    result = dict(view, **(_capture(text.encode()) if "middle" in ref else dict(stdout=text)))
    check(identity(result) == key, "changed Cython probe feedback or shell")
    return result
