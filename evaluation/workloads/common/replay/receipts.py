"""Recheck the private evidence common to timed and instrumented runs."""
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil

from evaluation.workloads.runner.backends import BRANCH_VARIANTS
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.main_report import cleanup_verified
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.setup.experiment.readiness import backing
from evaluation.workloads.common.sampling.provenance import read, rollout
from evaluation.setup.experiment.prepare import inventory
from evaluation.workloads.common.sampling.release import idle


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
    if graph.get("source", graph).get("schedule"):
        from evaluation.workloads.common.replay.replay import MAVEN_UNITS
        check(all(e.get("reader") == MAVEN_UNITS for e in result["events"]
                  if e["kind"] in ("TOOL", "ARTIFACT", "VERIFY")), "inconsistent Maven runtime reader")
    rollout.paths(folder, graph, result)
    return dict(backing=identity(payload), precheck_ns=ready["samples"][0]["ns"],
                finish_ns=begin + result["elapsed_ns"])


def release_runtime(folder, row):
    """Only for a newly run, audited cell. Recomputing the report never deletes files."""
    batch = folder.parents[2]
    with load_asb_runtime().writer_lock():
        raw = (folder / "result.json").read_bytes()
        result = json.loads(raw)
        run = Path(result["runtime"])
        backend = result["backend"]
        installed = read(folder / "prepared-cache.json")
        check(folder.resolve(strict=True) == folder and folder.parents[1] == batch / "replay"
              and sha256(raw).hexdigest() == row["result_sha256"] and result["status"] == "PASS"
              and cleanup_verified(result) and result["batch"] == batch.name
              and folder.name in ("S", "C") and backend == BRANCH_VARIANTS[folder.name]
              and run.parent == batch / "runtime" / backend and re.fullmatch("[0-9a-f]{16}", run.name)
              and installed["files"] and all(Path(f["path"]).is_relative_to(run) for f in installed["files"]),
              "unverified replay runtime")
        # install_cache uses hard links for the sealed payload. Verify that the
        # same inodes exist outside the disposable tree, including after unlink.
        root = Path(result["prepared_cache_root"])
        check(root.resolve(strict=True) == root
              and root.parent == batch.parent / "seed/prepared-caches" / backend, "foreign replay seed")
        prep = read(root / "prepared.json")
        check(prep["root"] == str(root) and prep["spec"]["backend"] == backend, "wrong preparation")
        payload, metadata = inventory(prep)
        check(identity(sorted(payload.values())) == row["backing"], "changed replay backing")
        idle(run)
        shutil.rmtree(run)
        check(inventory(prep) == (payload, metadata), "lost replay backing")
        with (batch / "runtime-released.json").open("xb") as out:
            out.write(canonical(dict(result_sha256=row["result_sha256"], backing=row["backing"])) + b"\n")


def serial(rows):
    """Require the observed order, including each group’s quiet preflight."""
    finish = 0
    seen = set()
    for row in rows:
        check(finish < row["precheck_ns"] < row["finish_ns"] and row["result_sha256"] not in seen,
              "overlapping, repeated or out-of-order replays")
        seen.add(row["result_sha256"])
        finish = row["finish_ns"]
