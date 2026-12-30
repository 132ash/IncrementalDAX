"""Validate replay cleanup, C4 full-release proofs and delivery timing."""
from statistics import mean

from evaluation.workloads.runner import metrics
from evaluation.workloads.runner.events import check

RELEASE = "c4-bpo-release"
FULL = "c4-bpo"


def clean(r):
    z = r["service_cleanup"]
    check(r["status"] == "PASS" and z["verified"] and z["credentials_removed"]
          and not any(v for k, v in z.items() if k not in ("verified", "credentials_removed")),
          "unfinished run or leaked resources")


def census(r, arm, sizes):
    events = r["events"]
    restored = [(e["kind"], e["branch_id"], e["release_restored"]) for e in events if "release_restored" in e]
    digest = "9898 817461269 bfa54d6eecd7a3d2a4840eddffb58eedd979627f5c6e88b8a5c8b7cb306a9d7c"
    check(restored == [("VERIFY", "r3m15", digest)], "invalid whole-release check")
    samples = [e for e in events if "release_cache" in e]
    expected = [("FORK", f"r{i}m{limit}", f"cut{i}") for i in range(4) for limit in (15, 8)]
    check(sorted((e["kind"], e["branch_id"], e["parent_branch_id"]) for e in samples)
          == (expected if arm == "S" else []), "wrong census scope")
    total = 0
    for e in samples:
        name, rows = e["branch_id"], e["release_cache"]
        depth = int(name[1]) + 1
        check(len(rows) == depth * 2, "incomplete release")
        for k, x in enumerate(rows):
            i, kind = divmod(k, 2)
            check(x["kind"] == ("train", "valid")[kind] and x["block"] == i
                  and x["size"] == sizes[i][1 + kind] and x["pages"] == (x["size"] + 4095) // 4096
                  and 0 <= x["resident"] <= x["pages"], "bad file census")
            total += 1
    return total


def timing(events):
    """Count delivery tools separately from the serial prefix of either C4 graph."""
    tools = [e for e in events if e["kind"] == "TOOL"]
    leaf = [e for e in tools if not e["branch_id"].startswith("cut")]
    if not leaf:
        return dict(prefix_s=None, prefix_tool_s=None, delivery_ms=None, delivery_root_mib=None)
    leaf_names = {e["branch_id"] for e in leaf}
    prefix = min(e["start_ns"] for e in events if e["kind"] == "FORK"
                 and e["branch_id"] in leaf_names)
    return dict(prefix_s=prefix / 1e9,
                prefix_tool_s=sum(e["elapsed_ns"] for e in tools if e["branch_id"].startswith("cut")) / 1e9,
                delivery_ms=mean(e["elapsed_ns"] for e in leaf) / 1e6,
                delivery_root_mib=sum(metrics.blocks(e, "read") for e in leaf) / metrics.M)
