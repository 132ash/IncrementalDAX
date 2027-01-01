"""The byte-precise df on C4 PaTR's pruned, read-only g0p1 path."""
from evaluation.workloads.runner.events import check

GRAPH = "44220306ecad11cccc46e5418fed0a04843e324edf3e0540a8eb25a0d7be9b55"
EXPECTED = "0437c5d871fb1a91322e7df685ede02c8d2b0ae4a866ad96f50a2ca3c5167072"
READER = "c4-root-statvfs-v1"
ORIGINAL = "/dev/vdb       67628847104 2804527104 61371572224   5% /"
STATIC = "/dev/vdb       67628847104 2804531200 61371568128   5% /"
INDEXED = "/dev/vdb       67628847104 2804535296 61371564032   5% /"
# Only the envd log allocation differed on these three observed read-only roots.
ROOTS = {int(line.split()[3]) // 1024: line for line in (ORIGINAL, STATIC, INDEXED)}


def selected(graph, op):
    return (graph.get("digest") == GRAPH and op.get("expected") == EXPECTED
            and op["kind"] == "TOOL" and op["command"].startswith("df -h /app /tmp; df -B1 /app; "))


def restore(view, available_kib):
    """Require the simultaneous statvfs reading and preserve every other byte."""
    check(view["exit_code"] == 0 and not view["stdout_truncated"] and "stdout_sha256" not in view,
          "unexpected C4 root inventory")
    lines = view["stdout"].split("\n")
    check(len(lines) > 4 and type(available_kib) is int and ROOTS.get(available_kib) == lines[4],
          "unexpected C4 root allocation")
    lines[4] = ORIGINAL
    return dict(view, stdout="\n".join(lines))
