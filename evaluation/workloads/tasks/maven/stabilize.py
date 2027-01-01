"""Edits to the log readers in the reviewed cZwTJ4aG trunk.

The caller verifies the original trajectory before editing. Keep the build,
log files, smoke tests and real process statuses intact.
"""

from itertools import groupby
import re
import shlex

from evaluation.workloads.runner.events import check, identity


# The Java compiler may emit sibling diagnostics in either order. Group by
# source and diagnostic class before the display limit, retaining duplicates,
# locations, severity, all text and the order of unrelated messages.
_WARNINGS = r"""
function flush(    i) {
    for (i=1; i<=n; i++) print lines[i]
    n=0
}
/^\[WARNING\] \/[^ ]+\.java:\[[0-9]+,[0-9]+\] \[[A-Za-z][A-Za-z0-9]*\] .+/ {
    file=$2
    sub(/:\[[0-9]+,[0-9]+\]$/, "", file)
    if (file!=last || $3!=category) flush()
    last=file
    category=$3
    for (i=++n; i>1 && lines[i-1]>$0; i--) lines[i]=lines[i-1]
    lines[i]=$0
    next
}
{ flush(); print }
END { flush() }
""".strip()

_SUMMARY = (r"s/^(\[INFO\] .+ \.{2,} (SUCCESS|FAILURE) \[) *"
            r"([0-9]+\.[0-9]{3} s|[0-9]+:[0-5][0-9] min)\]$/\1<duration>]/")


def edit(index, command):
    if index not in (18, 33):
        return command
    reader = "LC_ALL=C awk " + shlex.quote(_WARNINGS) if index == 18 else "sed -E " + shlex.quote(_SUMMARY)
    tail = ".log | sed -n '1,80p'"
    if command.count(tail) != 1:
        raise ValueError("unexpected Maven log reader")
    return command.replace(tail, ".log | " + reader + " | sed -n '1,80p'")


# b1p1 T5 and b0p0 T16 read compiler diagnostics, the former with a directory listing.
RULE = "stdout/compiler-group"
REGISTRATION = "81315308a1651f81ee1968c900874d7e36c5b4f8c3654ddadb3182aff558ac88"
PAIRS = {
    "ba5bd625ffbd423dacc411411b4b3557e54dc68d88d45721ce199a85b11bc543":
        "22f2dfc989119a43b6a165f4928ee671eff24f2e590675025bfbd7a1163757f1",
    "b803f257f059bc4ffac6dd58318c483e443a6ebef5b9377e35f194acdbf9b0e2":
        "f04220d1222d2e6ef03e00086ead8b292c123c83569f5c80182ac36afd418e26",
}
_WARNING = re.compile(r"^\[WARNING\] (/[^ ]+\.java):\[[0-9]+,[0-9]+\] (\[[A-Za-z][A-Za-z0-9]*\]) .+\n$")


def selected(graph, op):
    return (graph.get("scope") == "maven-derived-bpo" and graph.get("registration_digest") == REGISTRATION
            and op["kind"] == "TOOL"
            and PAIRS.get(identity(op["command"])) == op["expected"])


def project(graph, op, view):
    from evaluation.workloads.common.replay.replay import comparison
    check(selected(graph, op) and not view["stdout_truncated"] and "stdout_sha256" not in view,
          "not a reviewed compiler capture")
    out, rules = comparison(graph, view)
    lines = out["stdout"].splitlines(keepends=True)
    result = []
    for key, group in groupby(lines, lambda s: m.groups() if (m := _WARNING.fullmatch(s)) else None):
        result.extend(sorted(group) if key else group)
    rules = sorted([*rules, RULE])
    return dict(out, stdout="".join(result), comparison_rules=rules), rules
