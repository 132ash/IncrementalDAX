"""Shared key and disclosure rules for optional TVCache prefix hints."""
import re
import shlex

CUT_ROLES = ("inspect", "prepare")


def action_key(op):
    """Private and public traces have exactly the same key, including shell state."""
    key = dict(kind=op["kind"], command=op["command"], timeout=op["timeout"], stdin=op["stdin"],
               status=op["status"] if "status" in op else op["feedback"]["exit_code"], expected=op["expected"])
    if "role" in op:
        key["role"] = op["role"]
    return key


def suggestible(command):
    """Only surface short, recognizable setup/inspection pipelines, never inline code.

    This filters what a later path can see, never what can run in a VM.
    Complex shell syntax stays private even when labelled as inspection.
    """
    if len(command) > 900:
        return False
    command = re.sub(r"\b[12]?>\s*/dev/null(?=\s|$|[;|])", "", command)
    if re.search(r"[<>\x60#\\]|\$\(|(?<!&)&(?!&)|\b(?:exec|eval|apply|patch)\b", command):
        return False
    for part in re.split(r"[\n;|]|&&", command):
        try:
            words = shlex.split(part)
        except ValueError:
            return False
        if not words:
            continue
        if words[0] in ("pwd", "ls", "cd", "cat", "head", "tail", "stat", "wc", "du", "sort", "uniq",
                        "grep", "rg", "which", "file", "readlink", "find", "tar", "unzip", "mkdir", "mvn"):
            continue
        if words[0] == "git" and len(words) > 1 and words[1] in ("status", "ls-files", "rev-parse", "log"):
            continue
        if words[0] in ("python", "python3", "java", "javac") and len(words) == 2 and words[1] in (
                "-version", "--version", "-V"):
            continue
        if words[:2] == ["sed", "-n"] and len(words) > 2 and re.fullmatch(r"\d+(?:,\d+)?p", words[2]):
            continue
        return False
    return True
