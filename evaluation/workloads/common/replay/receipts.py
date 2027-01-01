"""Recheck the private evidence common to timed and instrumented runs."""
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil

from evaluation.workloads.runner.backends import BRANCH_VARIANTS
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.main_report import cleanup_verified
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.setup.experiment.readiness import asi_manifest, backing
from evaluation.workloads.common.sampling.provenance import read, rollout
from evaluation.setup.experiment.prepare import asi_config, inventory, pair, verify as verify_preparation
from evaluation.workloads.common.sampling.release import idle


def asi_seeds(base, upstream_only):
    """One BPO, one sealed image per backend. Earlier S/I receipts need no live seed."""
    fixed = read(base / "asi.json")
    check(re.fullmatch("[a-z0-9]+", fixed["task"]) and fixed["order"] in ("SIA", "A")
          and upstream_only == ("reused" in fixed or fixed["order"] == "A"), "unexpected ASI registration")
    prepared = {}
    for arm in "A" if upstream_only else "ASC":
        cfg = asi_config(base, arm)
        manifest = asi_manifest(base, arm)
        backend = BRANCH_VARIANTS[arm]
        directory = Path(cfg["image_cache_root"]) / backend
        pointer, = directory.glob("*.json")
        prep = read(pointer)
        root = Path(prep["root"])
        spec = prep["spec"]
        key = sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        check(pointer.resolve(strict=True) == pointer and pointer.stem == key
              and root.resolve(strict=True) == root and root.parent == directory
              and re.fullmatch(key[:16] + "-[a-f0-9]{12}", root.name)
              and spec["backend"] == backend and spec["build_id"] == manifest["build_id"]
              and spec["guest_kernel_sha256"] == manifest["artifacts"]["kernel"]["sha256"]
              and spec["storage_mode"] == ("overlaybd" if arm == "A" else "idax"),
              "foreign ASI preparation")
        check(verify_preparation(dict(expected_prepared=prep, backend=backend,
                                      build_id=manifest["build_id"])) == prep, "different ASI preparation")
        prepared[arm] = (pointer, prep)
    if not upstream_only:
        a, s, c = (prepared[arm][1] for arm in "ASC")
        check(a["spec"]["images"] == s["spec"]["images"] == c["spec"]["images"]
              and len({p["preparation_cgroup"] for p in (a, s, c)}) == 3, "unmatched ASI images or services")
        pair(s, c)
        upstream, _ = inventory(a)
        native, _ = inventory(s)
        check(set(upstream.values()).isdisjoint(native.values()), "upstream must convert its own image")
    return prepared


def shared_seed(base, *, asi=False, upstream_only=False):
    """S and D use one seed. Check the C links by stat before launching either arm."""
    if asi:
        asi_seeds(base, upstream_only)
        return
    check(not upstream_only, "upstream replay requires ASI")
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


def replay_seed(folder):
    base = folder.parents[3]
    if folder.name == "A":
        check((base / "asi.json").is_file() and folder.parents[2].name == folder.parent.name + "-r1-A",
              "unexpected upstream replay")
        return base / "upstream"
    return base / "seed"


def verify(folder, manifest, graph, target, ready, result):
    batch = folder.parents[2]
    seed = replay_seed(folder)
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
    if (batch.parent / "asi.json").is_file():
        image = graph["input"]["spec"]["image"]
        check(asi_config(batch.parent, folder.name) == read(seed / "target.json")
              and manifest == asi_manifest(batch.parent, folder.name)
              and result["build_id"] == manifest["build_id"] and result["image"] == image
              and [(entry["key"], entry["image"]) for entry in ready["prepared"] if entry["arm"] == folder.name]
              == [(key, image["reference"].split("@")[-1])], "different ASI replay image")
    begin = result["rollout_start_monotonic_ns"]
    check(begin > ready["samples"][-1]["ns"] and result["elapsed_ns"] > 0, "premature start")
    # Reconstruct commands, shell feedback, private writes, VM identities, RAM
    # lineage, DAX generations and all retirement / retain / release barriers.
    rollout.paths(folder, graph, result)
    return dict(backing=identity(payload), precheck_ns=ready["samples"][0]["ns"],
                finish_ns=begin + result["elapsed_ns"])


def release_runtime(folder, row):
    """Only for a newly run, audited cell. Recomputing the report never deletes files."""
    batch = folder.parents[2]
    seed = replay_seed(folder)
    with load_asb_runtime().writer_lock():
        raw = (folder / "result.json").read_bytes()
        result = json.loads(raw)
        run = Path(result["runtime"])
        backend = result["backend"]
        installed = read(folder / "prepared-cache.json")
        check(folder.resolve(strict=True) == folder and folder.parents[1] == batch / "replay"
              and sha256(raw).hexdigest() == row["result_sha256"] and result["status"] == "PASS"
              and cleanup_verified(result) and result["batch"] == batch.name
              and folder.name in ("A", "S", "C") and backend == BRANCH_VARIANTS[folder.name]
              and run.parent == batch / "runtime" / backend and re.fullmatch("[0-9a-f]{16}", run.name)
              and installed["files"] and all(Path(f["path"]).is_relative_to(run) for f in installed["files"]),
              "unverified replay runtime")
        # install_cache uses hard links for the sealed payload. Verify that the
        # same inodes exist outside the disposable tree, including after unlink.
        root = Path(result["prepared_cache_root"])
        check(root.resolve(strict=True) == root
              and root.parent == seed / "prepared-caches" / backend, "foreign replay seed")
        prep = read(root / "prepared.json")
        check(prep["root"] == str(root) and prep["spec"]["backend"] == backend, "wrong preparation")
        payload, metadata = inventory(prep)
        check(identity(sorted(payload.values())) == row["backing"], "changed replay backing")
        idle(run)
        shutil.rmtree(run)
        check(inventory(prep) == (payload, metadata), "lost replay backing")
        with (batch / "runtime-released.json").open("xb") as out:
            out.write(canonical(dict(result_sha256=row["result_sha256"], backing=row["backing"])) + b"\n")


def release_asi_seed(base, *, upstream_only=False):
    """Release only this batch's inodes after every new cell has been audited and retired."""
    from .bpo import check_release
    with load_asb_runtime().writer_lock():
        seeds = asi_seeds(base, upstream_only)
        fixed = read(base / "asi.json")
        graphs = fixed.get("graphs") or {fixed["task"] + "-rollout-bpo": fixed["digest"]}
        links = Counter()
        for arm, (pointer, prep) in seeds.items():
            root = Path(prep["root"])
            variant = "I" if arm == "C" else arm
            for label, digest in graphs.items():
                folder = base / f"{label}-r1-{variant}" / "replay" / label / arm
                check_release(folder)
                result = read(folder / "result.json")
                key, installed, payload = backing(folder)
                check(folder.resolve(strict=True) == folder and cleanup_verified(result)
                      and result["graph_id"] == digest and result["backend"] == BRANCH_VARIANTS[arm]
                      and result["build_id"] == prep["spec"]["build_id"]
                      and [result["image"]["reference"]] == prep["spec"]["images"]
                      and result["prepared_cache_key"] == key == pointer.stem
                      and result["prepared_cache_root"] == installed == str(root)
                      and payload == sorted(inventory(prep)[0].values()), "different ASI backing")
            idle(root)
            links.update((st.st_dev, st.st_ino) for p in root.rglob("*")
                         if not p.is_symlink() and p.is_file() for st in [p.stat()])
        for _, prep in seeds.values():
            for f in prep["files"]:
                info = (Path(prep["root"]) / f["path"]).stat()
                check(info.st_nlink == links[f["device"], f["inode"]], "referenced ASI preparation")
        with (base / "asi-seeds-released.json").open("xb") as out:
            out.write(canonical({arm: prep for arm, (_, prep) in seeds.items()}) + b"\n")
            out.flush()
            os.fsync(out.fileno())
        for pointer, prep in seeds.values():
            pointer.unlink()
            shutil.rmtree(prep["root"])


def serial(rows):
    """Require the observed order, including each group’s quiet preflight."""
    finish = 0
    seen = set()
    for row in rows:
        check(finish < row["precheck_ns"] < row["finish_ns"] and row["result_sha256"] not in seen,
              "overlapping, repeated or out-of-order replays")
        seen.add(row["result_sha256"])
        finish = row["finish_ns"]
