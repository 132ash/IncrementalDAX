"""Frozen workload budgets and scoped broker options for compatible builds."""
import json

BPO_TASKS = ("maven", "fasttext", "c4", "cython", "xarrayclean", "pdf")
ROLLOUT_TASKS = frozenset(BPO_TASKS)
COMPACT = {"IDAX_HANDOFF_COMPACT": "on"}
UPSTREAM_RETEST_GIB = 32
ASI_CAPS = {"A": UPSTREAM_RETEST_GIB, "S": 12, "I": 12}


def upstream_only(base):
    return any((base / key).is_file() for key in ("limited-source.json", "budget-source.json"))


def asi_cap(base, arm):
    """Use the registered per-system limits. Preserve the original closed receipts."""
    lock = base / "asi.json"
    policy = json.loads(lock.read_bytes()) if lock.is_file() else {}
    if "graphs" in policy:
        cap = policy.get("cap_gib")
        if (policy.get("order") != "SIA" or upstream_only(base) or "caps_gib" in policy
                or cap not in (12, 32) or policy["task"] in ("c4", "fasttext") and cap != 32):
            raise ValueError("invalid follow-up graph memory limits")
        return cap
    if "caps_gib" in policy:
        if policy["caps_gib"] != ASI_CAPS or policy.get("order") != "SIA" or upstream_only(base):
            raise ValueError("invalid three-system memory limits")
        return ASI_CAPS["I" if arm == "C" else arm]
    if upstream_only(base):
        if arm != "A":
            raise ValueError("memory retest admits only AgentENV")
        return UPSTREAM_RETEST_GIB
    return 12
