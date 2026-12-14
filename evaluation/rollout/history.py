"""Guidance for independent cold paths. Never use scores, messages or suffixes."""
from collections import Counter
import re

from .events import canonical, identity

# Restrict guidance to reproducible exploration and setup. A solution edit,
# running service or timing-dependent command ends the candidate prefix.
_PRIVATE = re.compile(
    r"\b(?:apply_patch|patch|tee|touch|rm|mv|nohup|sleep|mktemp|date|time|pytest|kill|"
    r"uuid|random|urandom|RANDOM|curl|wget|shutdown|reboot)\b|\$[!$]|(?<!&)&(?![>&])|"
    r"(?<![=>-])>(?![=&]|\s*/dev/null)|\.(?:write_text|write_bytes|write|unlink|rename)\s*\(|"
    r"\bopen\([^\n]*?,\s*['\"][wax]|\bsed\s+-\w*i|\bgit\s+(?:add|apply|checkout|restore|reset)\b"
)
# Looking up the location of a binary does not execute it. Strip only the
# lookup for classification. The full original bytes still enter the key.
_LOOKUP = re.compile(r"\b(?:command\s+-v|which|type\s+-P)\s+(?:curl|wget)\b")
_PYTHON_INPUT = re.compile(r"""[^\n;<>|&]*\bpython3?\s+(?:-\s*)?<<\s*(['"]?)(\w+)\1\s*""")
SELECTION = "subtrees-v2"


def is_private(command, selection):
    probe = _LOOKUP.sub("", command)
    if selection == SELECTION:
        # A comparison in a Python here-document is not a Bash redirect.
        # Inspect the body for writes as usual. Never change the evidence.
        header, _, body = probe.partition("\n")
        match = _PYTHON_INPUT.fullmatch(header)
        lines = body.splitlines()
        if match and lines and lines[-1] == match[2] and match[2] not in lines[:-1]:
            probe = header + "\n" + body.replace(">", " ")
    return bool(_PRIVATE.search(probe))


def history_commands(turns):
    return [[e["payload"]["command"] for e in turn[1:-1]] for turn in turns]


def history_key(turn, selection=SELECTION):
    """Exact ordered evidence at one complete, continuable shell boundary."""
    boundary = turn[-1]["payload"]
    if not boundary["continuable"] or boundary.get("truncated"):
        return None
    evidence = []
    for event in turn[1:-1]:
        p = event["payload"]
        obs = p["expected"]
        if (obs["exit_code"] or obs["signal"] or obs.get("timed_out")
                or obs.get("stdout_truncated") or obs.get("stderr_truncated")
                or not re.fullmatch("[a-f0-9]{64}", obs.get("shell_state_id", ""))
                or not re.fullmatch("[a-f0-9]{64}", p.get("feedback_id", ""))
                or p.get("feedback_truncated") or is_private(p["command"], selection)):
            return None
        evidence.append([p["command"], p.get("timeout", 180), obs, p["feedback_id"]])
    return canonical(evidence) if evidence else None


def reusable_turns(events, selection=SELECTION):
    """Extract only the contiguous opening. Do not pass verifier records to selection."""
    turns, turn = [], []
    for row in events:
        if row["kind"] in ("MODEL_WAIT", "TOOL", "TURN_END"):
            turn.append(row)
        if row["kind"] == "TURN_END":
            if history_key(turn, selection) is None:
                break
            turns.append(turn)
            turn = []
    return turns


def choose_reference(paths, previous, selection=SELECTION):
    """Prefer a shallow first split, then extend distinct, underused subtrees."""
    used = Counter(r["turns"] for r in previous)
    sources = Counter(r["source_branch_id"] for r in previous)
    keys = {name: [history_key(t, selection) for t in turns] for name, turns in paths.items()}
    candidates = []
    for name, path in keys.items():
        for depth in range(1, len(path) + 1):
            copies = sum(other[:depth] == path[:depth] for other in keys.values())
            # One third of the actual opening for path two. Then favor a
            # unique subtree and alternate sources, with stable ties by order.
            target = max(1, len(path) // 3) if len(paths) == 1 else len(path)
            rank = (copies, sources[name] > 1, used[depth], abs(target - depth))
            if selection == SELECTION and len(previous) >= 3:
                # Prefer a different source for the fourth path, including
                # when two previous paths expose the same reusable subtree.
                rank = (name == previous[-1]["source_branch_id"], *rank, sources[name])
            candidates.append((rank, name, depth))
    if candidates:
        _, name, depth = min(candidates, key=lambda c: c[0])
        commands = history_commands(paths[name][:depth])
    else:
        name, depth, commands = None, 0, []
    return dict(source_branch_id=name, turns=depth, prefix_sha256=identity(commands)), commands
