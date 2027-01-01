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
    donor = (graph.get("strategy") == "rollout-tvcache"
             and graph.get("continued_from") == "657e101b3025d20bff83ef6ff5c536e6147c7e2f805937518344b990e800cbe8")
    return (graph.get("scope") == "maven-derived-bpo" and (graph.get("registration_digest") == REGISTRATION or donor)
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


# g3p0's multi-file grep prefixes StatusLogger messages with file and line.
# Only the five clocks vary. Check the unmodified remainder against the sample.
READER = "maven-verbose-grep-v1"
_GREP = re.compile(
    r"(?m)^(\.smoke/svc-verbose\.out:([0-9]+):)"
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3,9}Z(?= (?:main|pool-1-thread-1) DEBUG )"
)
_CLOCKS = dict(zip(("30", "136", "145", "167", "171"),
                   ("360428532", "392336754", "395270557", "409486635", "409684301")))
VERBOSE = dict(reader=READER, pattern=_GREP.pattern, clocks=_CLOCKS, prefix="2027-01-01T11:37:12.",
               command="892f79c39d7adc65aed5ae9d3b1cf4ef531b2c661c7df5750087881ee92540ae",
               expected="a135992ca082bf4eb508f13a69a1d385345f04691450103f364c39066cebf1ae")


def verbose(graph, op):
    return (graph.get("task") == "maven" and graph.get("strategy") == "rollout-patr"
            and graph.get("registration_digest") == "46d09a2debdf86bd910d986d3bf256a8b2a7775c0328d50d4b1cce12b20fe3a4"
            and op["kind"] == "TOOL" and op.get("expected") == VERBOSE["expected"]
            and identity(op["command"]) == VERBOSE["command"])


def restore(view):
    text = view["stdout"]
    check([m[2] for m in _GREP.finditer(text)] == list(_CLOCKS), "different Log4j grep locations")
    value = _GREP.sub(lambda m: m[1] + VERBOSE["prefix"] + _CLOCKS[m[2]] + "Z", text)
    result = dict(view, stdout=value)
    check(identity(result) == VERBOSE["expected"], "different Log4j messages or shell")
    return result
