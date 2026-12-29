"""Recheck the private evidence common to timed and instrumented runs."""
from pathlib import Path

from evaluation.workloads.runner.backends import BRANCH_VARIANTS
from evaluation.workloads.runner.events import check, identity
from improvements.readiness.scripts.cold import backing
from improvements.readiness.scripts.firstread import read, rollout
from improvements.stream.scripts.prepare import inventory


def shared_seed(base):
    """S and D use one seed. Check the C links by stat before launching either arm."""
    arms = {}
    for arm in "SC":
        directory = base / "seed/prepared-caches" / BRANCH_VARIANTS[arm]
        records = arms[arm] = {}
        for pointer in directory.glob("*.json"):
            prep = read(pointer)
            image, = prep["spec"]["images"]
            check(image not in records and Path(prep["root"]).parent == directory, "foreign seed")
            records[image] = (*inventory(prep), prep["preparation_cgroup"])
    check(arms["S"] and arms["S"].keys() == arms["C"].keys(), "missing prepared image")
    for image, (data, metadata, cgroup) in arms["S"].items():
        other, private, service = arms["C"][image]
        check(data == other and metadata.keys() == private.keys() and cgroup != service
              and set(metadata.values()).isdisjoint(private.values()), "unmatched seed backing or service")


def verify(folder, manifest, graph, target, ready, result):
    batch = folder.parents[2]
    seed = batch.parent / "seed"
    check(list(batch.glob("replay/*/*")) == [folder] and result["batch"] == batch.name
          and target == dict(read(seed / "target.json"), repeat_of=str(seed),
                             runtime_root=str(batch / "runtime")), "mixed or reused replay group")
    check(result["backend"] == BRANCH_VARIANTS[folder.name] and
          result["guest_kernel_sha256"] == manifest["artifacts"]["kernel"]["sha256"]
          and result["host_cache_policy"] == "zero-residency-v1" and result["guest_cache_policy"] == "natural",
          "wrong build or cache controls")
    key, root, payload = backing(folder)
    check((key, root) == (result["prepared_cache_key"], result["prepared_cache_root"])
          and Path(root).parent == seed / "prepared-caches" / result["backend"],
          "unmatched prepared image")
    begin = result["rollout_start_monotonic_ns"]
    check(begin > ready["samples"][-1]["ns"] and result["elapsed_ns"] > 0, "premature start")
    # Reconstruct commands, shell feedback, private writes, VM identities, RAM
    # lineage, DAX generations and all retirement / retain / release barriers.
    rollout.paths(folder, graph, result)
    return dict(backing=identity(payload), precheck_ns=ready["samples"][0]["ns"],
                finish_ns=begin + result["elapsed_ns"])


def serial(rows):
    """Require the observed order, including each group’s quiet preflight."""
    finish = 0
    seen = set()
    for row in rows:
        check(finish < row["precheck_ns"] < row["finish_ns"] and row["result_sha256"] not in seen,
              "overlapping, repeated or out-of-order replays")
        seen.add(row["result_sha256"])
        finish = row["finish_ns"]
