"""Two complete observations of the read-only b0p2 inspection with pipefail."""
import json
from pathlib import Path

from evaluation.workloads.runner.events import canonical, check, identity

GRAPH = "d0fa8ee6b9388ec9a4bf2b34502390ae49463857c0c47e0ff8488e0a54025e54"
REVISED = "9592ce0b87a34a58baf84c25a7d7663f71d516a6a07c4bfa27053ae1198a15ec"

POLICY = dict(
    branch="b0p2", operation=4,
    command_sha256="a93dd72cce6d1b89919c201bf89f9c5eefce2486543a6c02ef1cdbcf76e3631e",
    op_sha256="437a4ea4681aaabba22245a430e79996cab5d0576d64a2bd84b21941716bb8d8",
    observations=[
        # awk receives SIGPIPE, or finishes before head closes and reaches grep.
        dict(status=141, feedback="8f3e97e73e903189a1c8f02986455f3a2653e50308e679b02d557afda35b403e"),
        dict(status=2, feedback="62247b17f90ed392e2ae66a3020d9e6e5495bb9ccc400176be8ade29682166f5"),
    ],
)


def applies(digest):
    return digest == REVISED


def registered(folder, graph):
    """A historical S/I receipt without the ASI registration keeps its original single digest."""
    label = "xarrayclean-rollout-bpo"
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
    return (raw == canonical(data) + b"\n" and data.get("task") == "xarrayclean"
            and data.get("digest") == graph["digest"] and applies(graph["digest"])
            and data.get("inspection") == POLICY)


def matched(graph, op, event, *, folder=None, receipt=None):
    """Select an exact expectation for comparison without editing the command, graph or receipt."""
    if (not applies(graph.get("digest")) or event.get("branch_id") != POLICY["branch"]
            or event.get("index") != POLICY["operation"] - 1 or event.get("kind") != "TOOL"):
        return op
    if receipt is not None:
        check(event.get("raw_feedback_id") == event.get("feedback_id"), "changed inspection feedback digest")
    original, alternate = POLICY["observations"]
    if (event.get("exit_code") != alternate["status"] or event.get("raw_feedback_id") != alternate["feedback"]
            or event.get("feedback_id") != alternate["feedback"] or op.get("status") != original["status"]
            or op.get("expected") != original["feedback"] or identity(op) != POLICY["op_sha256"]
            or identity(op["command"]) != POLICY["command_sha256"]):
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
        folder = batch / "replay" / "xarrayclean-rollout-bpo" / receipt["variant"]
    if not registered(folder, graph):
        return op
    return dict(op, status=alternate["status"], expected=alternate["feedback"])
