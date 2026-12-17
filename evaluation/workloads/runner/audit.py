"""Check effective capture and guest switches. Retire only verified disposable RAM links."""
from pathlib import Path
import re
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, get_profile
from evaluation.workloads.runner.events import check
from .policy import COMPACT
from .ram_verify import validate_timing


def check_policy(receipt, policy):
    compact = policy == "C-compact"
    backend = BRANCH_VARIANTS["C" if compact else policy]
    expected = get_profile(backend, fair=True)["env"] | (COMPACT if compact else {})
    check(receipt["requested"]["env"] == expected, "inconsistent requested environment")
    for event in receipt["events"]:
        if event["kind"] != "SNAPSHOT" or policy == "A":
            continue
        c = event["dax"]["capture"]
        check(c["handoff_budget_us"] == 0 and c["handoff_compact"] is compact,
              "broker flags differ from policy")
        check(c["base_installed_pages"] + c["incremental_installed_pages"] == c["installed_pages"],
              "invalid install counts")
        validate_timing(event, stream=False)


def readbacks(receipt):
    for event in receipt["events"]:
        for key in ("guest_capabilities", "exit_guest_capabilities"):
            cache = event.get(key, {}).get("native_cache")
            if not cache:
                continue
            for switch, default in (("dirty_gaps", "N"), ("full_overwrite", "Y")):
                check(cache[switch] == receipt["switches"].get(switch, default),
                      "guest readback differs for " + switch)
            if "demand_batch" in cache or "demand_batch" in receipt["switches"]:
                check(cache.get("demand_batch") == receipt["switches"].get("demand_batch", "Y"),
                      "guest readback differs for demand_batch")
            counts = [int(v) for v in cache["gap_counts"].split()]
            check(len(counts) == 4 and min(counts) >= 0, "invalid guest gap counts")
            yield dict(branch=event["branch_id"], event=event["kind"],
                       dirty_gaps=cache["dirty_gaps"], full_overwrite=cache["full_overwrite"],
                       demand_batch=cache.get("demand_batch"),
                       **dict(zip(("maps", "fallbacks", "activations", "gap_pages"), counts)))


def retire(root, result):
    """Remove only disposable, digest-named managed links in this finished run.

    The repository outlives the service. Never touch prepared caches, unverified
    attempts, other runs, source files or logs.
    """
    if result["status"] != "PASS" or not result["service_cleanup"]["verified"]:
        return
    run = Path(result["runtime"])
    backend = result["backend"]
    check(re.fullmatch(r"agentenv-upstream|idax-[a-z-]+", backend)
          and run.parent == root.resolve() / "runtime" / backend
          and re.fullmatch("[0-9a-f]{16}", run.name), "unowned runtime")
    directory = run / "service/snapshot-store/repository/managed-layers"
    check(directory.resolve() == directory, "unexpected redirect")
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        if (re.fullmatch(r"sha256_[0-9a-f]{64}\.overlaybd\.commit", path.name)
                and not path.is_symlink() and path.is_file()):
            path.unlink()
