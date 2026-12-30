"""One shared offline development environment, two independent shell sessions."""
import re

from evaluation.workloads.runner.events import check


PROVIDER_QUERY = ("grep -nE '(provider|Provider|factory)' "
                  "log4j-api/src/main/java/org/apache/logging/log4j/util/ProviderUtil.java | head -40")
ARTIFACT = "sha256sum smoke.sh"
VERIFY = ('test -s smoke.sh && bash -n smoke.sh && test "$(cat smoke.out)" = "INFO order=42" '
          '&& test "$(wc -l < smoke.out)" -eq 1 && test ! -s smoke.err')

_CLOCK = re.compile(r"(?m)^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3,9}Z"
                    r"(?= main ERROR Log4j API could not find a logging provider\.$)")


def feedback(view):
    """Preserve the failed experiment, including the exact provider error."""
    if view["stdout_truncated"]:
        return view
    text = view["stdout"]
    match = _CLOCK.search(text)
    if match:
        # One developer also ran wc on that single-line diagnostic.
        length = len(text[match.start():].split("\n", 1)[0].encode()) + 1
        prefix = f"result 0\n{length} smoke.out\n 0 smoke.err\n{length} total\n"
        if text[:match.start()] == prefix:
            text = prefix.replace(str(length), "<length>") + text[match.start():]
        text = _CLOCK.sub("<timestamp>", text)
    return dict(view, stdout=text)


def audit(graph):
    check(graph["task"] == "maven" and graph["origin"] == "codex-session"
          and graph["capacity"] == 2, "wrong offline smoke task")
    first, last = graph["waves"]
    parent, = first["paths"]
    check((parent["id"], parent["parent"], parent["save"]) == ("setup", None, "setup")
          and not first["release"] and last["release"] == ["setup"]
          and [p["id"] for p in last["paths"]] == ["alpha", "beta"], "wrong session fork")
    for path in (parent, *last["paths"]):
        ops = path["ops"]
        if path is not parent:
            check(path["parent"] == "setup" and not path["save"]
                  and [(o["kind"], o["command"]) for o in ops[-2:]] ==
                  [("ARTIFACT", ARTIFACT), ("VERIFY", VERIFY)], "missing session verdict")
            ops = ops[:-2]
        for op in path["ops"]:
            if "alternate" in op:
                alt = op["alternate"]
                check(op["kind"] == "TOOL" and op["command"].splitlines()[-1] == PROVIDER_QUERY
                      and op["status"] == 0 and alt["status"] == 141
                      and alt.keys() == {"status", "expected"} and alt["expected"] != op["expected"]
                      and re.fullmatch("[a-f0-9]{64}", alt["expected"]), "unexpected alternate")
        check(ops and all(o["kind"] == "TOOL" and o["command"] and not o["stdin"]
                          and o["timeout"] == 900 for o in ops), "invalid shell actions")
