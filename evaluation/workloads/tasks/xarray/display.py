"""Additional display-only adjustments reviewed before freezing the gtaDFicw branches."""
import re

from evaluation.workloads.common.sampling.derived import PYTEST_SCOPE
from evaluation.workloads.runner.events import check, identity

RULE = "stdout/pytest-empty-duration"
REGISTRATION = "07d81efd29fa90ad1439102c471dc9d58e73d3d45bcfa6168e35471fa2775615"
EMPTY = re.compile(r"(?m)^no tests ran in [0-9]+\.[0-9]+s$")
# Unchanged test commands and the exact raw nonzero responses in the upstream VM.
PAIRS = {
    "60e0bfde14d7d10be5dae19b229631239748791060bea7324bf448a11ea1a79e":
        "58d77d79b1c7e95b8aa2db3802aa920dc9403112c131974a01b74f3da78f8765",
    "0f53ef2680f4506463e16b12c8714a1aa2f98cf5b0d2fd8bd75b3e261c6b6577":
        "5a5f7b29b958d959f2f75c5ce950acaec89d83bc96dbf3f70f57f07415028ab4",
    "d0ae2b8027ff3c9e6fbed1d0e67fd7f036f4b65702a41f1fa6b62c924980660e":
        "c657dc98968678e62bc940ffb7e684ee41f6ed08ac2133ca91b41a3b94f15193",
}


def selected(graph, op):
    from .pipeline import REVISED
    donor = graph.get("strategy") == "rollout-tvcache" and graph.get("continued_from") == REVISED
    return (graph.get("scope") == PYTEST_SCOPE and (graph.get("registration_digest") == REGISTRATION or donor)
            and op["kind"] == "TOOL"
            and PAIRS.get(identity(op["command"])) == op["expected"])


def project(graph, op, view):
    check(selected(graph, op) and view["exit_code"] in (1, 4)
          and not view["stdout_truncated"] and "stdout_sha256" not in view, "unexpected empty test capture")
    output, count = EMPTY.subn("no tests ran in <duration>s", view["stdout"])
    check(count == 1, "missing or repeated empty test summary")
    return dict(view, stdout=output, comparison_rules=[RULE]), [RULE]
