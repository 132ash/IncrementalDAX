"""Bind the two observed statuses of a pipeline to one frozen TOOL and ASI cell."""
import json
from pathlib import Path

from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.tasks.cython import display as cython, functions
from evaluation.workloads.tasks.pdf import display as pdf, loopback
from evaluation.workloads.tasks.xarray import pipeline as xarray


def applies(digest):
    return xarray.applies(digest) or digest in (cython.PATR, pdf.PATR)


def policy_for(digest):
    if digest == pdf.PATR:
        return "pdf", loopback.GRAPH, pdf.INSPECTION
    if digest == cython.PATR:
        return "cython", functions.REVISED, cython.INSPECTION
    return "xarrayclean", xarray.REVISED, xarray.TV_POLICY if digest == xarray.TV else xarray.POLICY


def registered(folder, graph):
    """A historical S/I receipt without the ASI registration keeps its original single digest."""
    digest = graph["digest"]
    task, bpo, policy = policy_for(digest)
    label = task + "-" + graph["strategy"]
    arm = folder.name
    variant = "I" if arm == "C" else arm
    if arm not in ("A", "S", "C") or folder.parts[-4:] != (
            f"{label}-r1-{variant}", "replay", label, arm):
        return False
    lock = folder.parents[3] / "asi.json"
    if not lock.is_file() or lock.is_symlink():
        return False
    raw = lock.read_bytes()
    data = json.loads(raw)
    if raw != canonical(data) + b"\n" or data.get("task") != task or data.get("inspection") != policy:
        return False
    if digest == xarray.REVISED:
        return label == "xarrayclean-rollout-bpo" and data.get("digest") == digest
    strategy = "rollout-tvcache" if digest == xarray.TV else "rollout-patr"
    return (digest in (xarray.TV, cython.PATR, pdf.PATR) and graph["strategy"] == strategy
            and data.get("bpo") == bpo and data.get("graphs", {}).get(label) == digest)


def matched(graph, op, event, *, folder=None, receipt=None):
    """Select an exact expectation for comparison without editing the command, graph or receipt."""
    task, _, policy = policy_for(graph.get("digest"))
    if (not applies(graph.get("digest")) or event.get("branch_id") != policy["branch"]
            or event.get("index") != policy["operation"] - 1 or event.get("kind") != "TOOL"):
        return op
    if receipt is not None:
        check(event.get("raw_feedback_id") == event.get("feedback_id"), "changed inspection feedback digest")
    original, alternate = policy["observations"]
    if (event.get("exit_code") != alternate["status"] or event.get("raw_feedback_id") != alternate["feedback"]
            or event.get("feedback_id") != alternate["feedback"] or op.get("status") != original["status"]
            or op.get("expected") != original["feedback"] or identity(op) != policy["op_sha256"]
            or identity(op["command"]) != policy["command_sha256"]):
        return op
    from evaluation.workloads.runner.engine import graph_id
    if graph_id(graph) != graph["digest"]:
        return op
    if folder is None:
        # Event-only verification runs both before and after the disposable runtime is released.
        runtime = Path(receipt.get("runtime", ""))
        if not runtime.is_absolute() or len(runtime.parents) < 4:
            return op
        batch = runtime.parents[2]
        folder = batch / "replay" / (task + "-" + graph["strategy"]) / receipt["variant"]
    if not registered(folder, graph):
        return op
    return dict(op, status=alternate["status"], expected=alternate["feedback"])
