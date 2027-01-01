"""Verify the two calendar-dependent Browserslist warnings in the PDF.js budget replay."""
from datetime import datetime, timezone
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


def registration(previous=None):
    """Pin the calendar at registration. Recomputing an old receipt never widens its window."""
    now = datetime.now(timezone.utc)
    age = max(POLICY["current"], 10 + (now.year - 2027) * 12 + now.month - 1)
    if previous is not None:
        saved = previous.get("current")
        check(type(saved) is int and POLICY["current"] <= saved <= age, "invalid Browserslist month")
        age = saved
    return dict(POLICY, current=age)


def selected(graph, op, folder):
    if loopback.inherited(graph):
        return graph["strategy"] == "rollout-tvcache" and op["kind"] == "TOOL" and identity(op) in LINES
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
    if lock.get("digest") != loopback.GRAPH or lock.get("browserslist") != registration(lock.get("browserslist")):
        return False
    if lock.get("order") == "SIA":
        return lock.get("caps_gib") == ASI_CAPS and lock.get("task") == "pdf"
    return (arm == "A" and (base / "budget-source.json").is_file()
            and lock.get("cap_gib") == 32 and lock.get("order") == "A")


def restore(op, view, folder=None):
    """Compare against the original digest, keeping the unmodified capture and raw ID."""
    check(view["exit_code"] == 0 and not view["stdout_truncated"] and "stdout_sha256" not in view,
          "unexpected Browserslist capture")
    lines = view["stdout"].split("\n")
    index = LINES[identity(op)]
    policy = registration()
    if folder and len(folder.parents) >= 4:
        path = folder.parents[3] / "asi.json"
        if path.is_file():
            policy = registration(json.loads(path.read_bytes()).get("browserslist"))
    check(len(lines) > index and lines[index] in
          (WARNING.format(age) for age in range(policy["original"], policy["current"] + 1)),
          "unexpected Browserslist warning")
    lines[index] = WARNING.format(policy["original"])
    return dict(view, stdout="\n".join(lines))
