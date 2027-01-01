"""Verify the two calendar-dependent Browserslist warnings in the PDF.js budget replay."""
import json

from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.policy import ASI_CAPS
from . import loopback

READER = "pdf-browserslist-age-v1"
# Entire frozen operation, including original feedback -> zero-based stdout line.
LINES = {
    "cc293b6c48cc20216e552db64940a6d59bf79c572f27f80d6529bbd52b63769f": 9,
    "c4768daf7db2ff25c28039de073a0053b7353730e08bd41f30ec666e9b662f34": 43,
}
WARNING = "Browserslist: browsers data (caniuse-lite) is {} months old. Please run:"
POLICY = dict(reader=READER, lines=identity(LINES), warning=identity(WARNING), original=9, current=10)


def selected(graph, op, folder):
    if not (folder and loopback.applies(graph) and op["kind"] == "TOOL" and identity(op) in LINES):
        return False
    arm = folder.name
    variant = "I" if arm == "C" else arm
    if arm not in ("A", "S", "C") or folder.parts[-4:] != (
            f"pdf-rollout-bpo-r1-{variant}", "replay", "pdf-rollout-bpo", arm):
        return False
    base = folder.parents[3]
    path = base / "asi.json"
    if not path.is_file() or path.is_symlink():
        return False
    lock = json.loads(path.read_bytes())
    if lock.get("digest") != loopback.GRAPH or lock.get("browserslist") != POLICY:
        return False
    if lock.get("order") == "SIA":
        return lock.get("caps_gib") == ASI_CAPS and lock.get("task") == "pdf"
    return (arm == "A" and (base / "budget-source.json").is_file()
            and lock.get("cap_gib") == 32 and lock.get("order") == "A")


def restore(op, view):
    """Compare against the original digest, keeping the unmodified capture and raw ID."""
    check(view["exit_code"] == 0 and not view["stdout_truncated"] and "stdout_sha256" not in view,
          "unexpected Browserslist capture")
    lines = view["stdout"].split("\n")
    index = LINES[identity(op)]
    old, new = (WARNING.format(POLICY[key]) for key in ("original", "current"))
    check(len(lines) > index and lines[index] in (old, new), "unexpected Browserslist warning")
    lines[index] = old
    return dict(view, stdout="\n".join(lines))
