"""Restore the original order of four complete Jasmine pending-test lists."""
import re

from evaluation.workloads.runner.events import canonical, check, identity
from . import loopback

READER = "pdf-pending-order-v1"
# Command -> original feedback, first list line (zero based), original sequence
# of ranks among the sorted names. No captured text is stored here.
RECORDS = {
    "7cfceedc378fade41c4a5afff03cce756fab488ac4a56024f7f12af6cad4f0ee":
        ("e0bc8bc2b4ded2d1cb139977306ef0b461858fa3045d35cfae0633f68b596bb5", 5,
         "24211f23252220000102190c180d0f1410131116120b150e17090405060807030a261b1a1e1d1c2b2c2a30313234333637352729282d2f2e"),
    "bccdd69fe0c9399fdef2309b6e17bf5421635ce3f094ae09a04da739288018f7":
        ("c207f28dc6708f905cb5b67b55f877b8bb75677c9016bc8cb04ce30f1bddf71f", 89,
         "2927283132302600010215091112070508030604140b13160d190e0f100c18170a201f24232221251c1a1d1e1b34332f2e2d2a2b2c353637"),
    "eaa5232fb542c4e06196b23169f9d5669612dd7e493de943cf947d827867acdf":
        ("b1564ce63115d43fdec012847716407b3acef657219ce5b50bd995c6a1030346", 18,
         "010200262320242122251f1b1d1e1c1a0f08070403050610150d0a12110e19170c18160914130b37363533342928272d2f2e3032312a2c2b"),
    "d04bb135e1ee4876b02892c553f399202c8f254040dfdf7727e7dae59c974bcb":
        ("00c7d31d0b171b8aa8109c921e3a9a50a4bf07f650a7297e9c5b7190fc617b5d", 1,
         "2927282d2f2e31323033342a2c2b3537360002010f0a121709130b1510160c0e140508060703040d1918111b1d1c1e1a2522201f24212326"),
}
SUMMARY = re.compile(r"[0-9]+ specs, 0 failures, 56 pending specs")


def receipt():
    return canonical(dict(graph=loopback.GRAPH, reader=READER, records=identity(RECORDS),
                          summary=identity(SUMMARY.pattern))) + b"\n"


def selected(source, op):
    donor = loopback.inherited(source) and source["strategy"] == "rollout-tvcache"
    if not (donor or loopback.applies(source)) or op["kind"] != "TOOL":
        return False
    record = RECORDS.get(identity(op["command"]))
    return bool(record and record[0] == op["expected"])


def restore(op, view):
    check(not view["stdout_truncated"] and "stdout_sha256" not in view and view["exit_code"] == 0,
          "unexpected pending list capture")
    _, start, ranks = RECORDS[identity(op["command"])]
    lines = view["stdout"].split("\n")
    order = bytes.fromhex(ranks)
    end = start + 56
    check(sorted(order) == list(range(56)) and len(lines) > end and SUMMARY.fullmatch(lines[end]),
          "incomplete pending list")
    names = []
    for index, line in enumerate(lines[start:end], 1):
        prefix = f"{index}) "
        check(line.startswith(prefix) and len(line) > len(prefix), "invalid Jasmine pending index")
        names.append(line[len(prefix):])
    names.sort()
    lines[start:end] = [f"{i}) {names[n]}" for i, n in enumerate(order, 1)]
    return dict(view, stdout="\n".join(lines))
