"""Recognize Maven events and choose candidate cuts from actual tool feedback."""
import re

from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.common.sampling.hints import CUT_ROLES, action_key, suggestible


# Recognize a compiler invocation, not a directory listing, version check or
# inspection of a build log. The complete command (including diagnostics) runs
# before taking the checkpoint. Audit the actual build evidence separately.
BUILD = re.compile(
    r'(?:^|[;&|(])\s*(?:(?:[A-Za-z_]\w*=\S+|env|time|command)\s+)*'
    r'(?:[^\s;&|]*/)?(?:mvnw?["\']?\s+[^;&|\n]*?(?<![\w-])(?:compile|test-compile|test|package|verify|install)\b'
    r'|javac["\']?\s+[^;&|\n]*(?:\.java\b|@\S+))', re.M)


def _shareable(command):
    """Permit simple toolchain exports and build log redirection but no inline solutions."""
    command = command.replace("\\\n", " ")
    if len(command) > 900 or re.search(r"(?i)smoke\.sh|\.java\b|<<|(?:-exec|\bpatch\b|:exec\b)", command):
        return False
    command = re.sub(r"\s+>\s*(?:/tmp/|[.]/)?[\w.-]+(?:\s+2>&1)?(?=\s|$|[;|])", "", command)
    for part in re.split(r"[\n;]|&&", command):
        part = part.strip()
        if re.fullmatch(r'(?:export\s+)?(?:[A-Z_]\w*=["\w{}$/.:\-]+\s*)+', part):
            continue
        if not suggestible(part):
            return False
    return True


def suggestions(pilots):
    """Assign a single pilot once. Exact prefix keys rule out switching pilots after a divergence."""
    assignments, offers = {}, {}
    for i, path in enumerate(pilots):
        origin, prefix, short = path["id"], [], 0
        catalog = offers[origin] = {}
        for op in path["ops"]:
            if op["kind"] != "TOOL":
                continue
            command, role = op["command"], op["role"]
            build = BUILD.search(command.replace("\\\n", " "))
            if (role not in CUT_ROLES and not build) or not _shareable(command):
                break
            catalog[identity(prefix)] = dict(command=command, role=role, origins=[origin])
            prefix.append(action_key(op))
            if build:
                break
            if role == "prepare" and prefix[-1]["status"] == 0:
                short = len(prefix)
        for j in range(3):
            length = len(prefix) if j else short or min(1, len(prefix))
            assignments[f"t{2+3*i+j}"] = dict(origin=origin, length=length)
    return dict(assignments=assignments, offers=offers)


_SETUP = re.compile(
    r'(?:^|[;&|(])\s*(?:(?:export\s+)?(?:JAVA_HOME|MAVEN_HOME|M2_HOME|PATH)=|'
    r'(?:tar\s+[^;&|\n]*\bx\w*|unzip|(?:cp|ln|rsync)\s+[^;&|\n]*(?:jdk|maven|\.m2|offline-cache))\b)', re.M)
_RUN = re.compile(
    r'(?:^|[;&|(])\s*(?:(?:[A-Za-z_]\w*=\S+|env|time|command)\s+)*'
    r'(?:(?:(?:ba)?sh\s+)?(?:[^\s;&|]*/)?smoke\.sh\s+(?:INFO|DEBUG)\b'
    r'|(?:[^\s;&|]*/)?java["\']?\s+(?!-+version\b)\S+)', re.M)
_STEPS = ("setup", "build", "build-ok", "runtime")


def event_for(op):
    """Grade the operation that actually returned, including its recorded exit status.

    These are exploration signals. Only the terminal verifier decides delivery.
    """
    command = op["command"].replace("\\\n", " ")
    # Script contents on stdin are not themselves invocations in this shell.
    if "<<" in command:
        command = command.split("<<", 1)[0]
    ok = action_key(op)["status"] == 0
    if _RUN.search(command):
        return "runtime"
    if BUILD.search(command):
        return "build-ok" if ok else "build"
    if ok and _SETUP.search(command):
        return "setup"


def pause(name, op, candidates):
    if name.startswith("trunk"):
        if len(candidates) == 3:
            return None
        event = event_for(op)
        if event and (not candidates or _STEPS.index(event) > _STEPS.index(candidates[-1]["reason"])):
            return event
    elif name.startswith("g"):
        generation = int(name[1])
        event = event_for(op)
        if generation == 0 or generation == 1 and event != "setup" or generation == 2 and event == "runtime":
            return event


def winner(paths, endings):
    """Submitted paths do not compete. Stable order breaks ties by path index."""
    eligible = [p for p in paths if endings.get(p["id"]) != "submitted"]
    if not eligible:
        return None
    def quality(p):
        op = next(o for o in reversed(p["ops"]) if o["kind"] == "TOOL")
        reason = event_for(op)
        check(reason in _STEPS, "missing Maven progress")
        return _STEPS.index(reason), action_key(op)["status"] == 0
    best = max(eligible, key=quality)
    return dict(parent=best["id"], reason=_STEPS[quality(best)[0]])


def select(candidates, final_segment):
    # Every earlier cut leads to at least the tool that triggered the next cut.
    # A last checkpoint followed immediately by submit has no exploration left.
    more = any(o["kind"] == "TOOL" for o in final_segment["ops"])
    return [c["parent"] for c in (candidates if more else candidates[:-1])]
