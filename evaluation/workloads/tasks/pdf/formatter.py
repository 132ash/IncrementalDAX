"""Check the four Prettier displays against the original complete feedback digests."""
import re

from evaluation.workloads.runner.events import canonical, check, identity
from . import loopback


READER = "pdf-prettier-ms-v1"
# Command digest -> original full feedback digest and displayed milliseconds.
RECORDS = {
    "614cff19da733df0304d75d541ca4a375fe96217d39656884a45d4b4dd334108":
        ("7b4f441706a22d2b7ab3a5e163b911e7b86f67f439f338a02e652e6a6a6bfe37", 203),
    "212793114e5839018f1b201ed761caac32cd1970d0e23d94ecb0f643c1252327":
        ("03328a8e31efdff2337592cf1ce126f206b718320e3e86748a6ff54d088121ab", 230),
    "4dcdaa9b95b7a0b48e2e3256a22b985e77d1046cb8a6232586ac32910373c4b5":
        ("09bb3c795cf489db0cbcfe6cb1e92282b0f994aea1fcefc8441ca03dee45679b", 192),
    "a6817c7cab56ecbc72bafb92ae12a2f36a3dfe595b3d20ad5ba1826a9f86b76a":
        ("f6b12e320719144e351b1e9d8159ff42d49eff6df7707724c7557c57f7ab2313", 223),
}
LINE = re.compile(r"(?m)^(test/unit/evaluator_spec\.js )[0-9]+(ms(?: \(unchanged\))?)$")


def receipt():
    return canonical(dict(graph=loopback.GRAPH, reader=READER, records=identity(RECORDS),
                          pattern=identity(LINE.pattern))) + b"\n"


def selected(source, op):
    donor = loopback.inherited(source) and source["strategy"] == "rollout-tvcache"
    if not (donor or loopback.applies(source)) or op["kind"] != "TOOL":
        return False
    record = RECORDS.get(identity(op["command"]))
    return bool(record and record[0] == op["expected"])


def restore(op, view):
    check(not view["stdout_truncated"] and "stdout_sha256" not in view and view["exit_code"] == 0,
          "unexpected formatter capture")
    _, ms = RECORDS[identity(op["command"])]
    value, n = LINE.subn(lambda m: f"{m[1]}{ms}{m[2]}", view["stdout"])
    check(n == 1, "missing or repeated formatter line")
    return dict(view, stdout=value)
