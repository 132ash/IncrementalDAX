"""Retire disposable upstream layers after checking the batch's own receipts."""
from collections import Counter
import os
from pathlib import Path
import re
import shutil

from evaluation.workloads.common.sampling.request_queue import CODEX_STATE, STATE, sampling_lease
from evaluation.workloads.common.sampling.rollout import FORK_SCOPES
from evaluation.workloads.common.graphs.rollout_inventory import BPO_SCOPES, FLASH_REGISTRATION, check_binding, check_registration
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.common.sampling.provenance import clean, read, rollout


def idle(directory):
    check(directory.resolve(strict=True) == directory and directory.is_dir(), "foreign runtime path")
    prefix = str(directory) + "/"
    check(str(directory) not in Path("/proc/self/mountinfo").read_text(), "mounted runtime")
    for process in Path("/proc").glob("[0-9]*"):
        try:
            for fd in [process / "cwd", process / "root", *(process / "fd").iterdir()]:
                try:
                    target = os.readlink(fd)
                except FileNotFoundError:
                    continue
                check(target != str(directory) and not target.startswith(prefix), "active runtime handle")
            check(prefix not in (process / "maps").read_text(errors="replace"), "active runtime mapping")
        except (FileNotFoundError, ProcessLookupError):
            continue


def release_completed(base, task):
    """One preparation backs all registered policies for this task."""
    flash = (base / FLASH_REGISTRATION).exists()
    with sampling_lease(STATE if flash else CODEX_STATE):
        expected = check_registration(base, codex=not flash, flash=flash)
        rows = [r for r in expected if r["task"] == task]
        continued = bool(expected[0].get("continued_from"))
        if continued:
            rows = rows[1:]  # original BPO has its own release receipt
        check(len(rows) == (2 if continued else 1 if expected[0].get("scope") in (*FORK_SCOPES, *BPO_SCOPES) else 3),
              "unexpected task")
        cases = [(row["graph"], base / "upstream/sample" / row["graph"], row["input_digest"]) for row in rows]
        for _, folder, _ in cases:
            check_binding(read(folder / "trajectory.json"), expected)
        if continued:
            release_cases(base, task, cases, keep_image=True)
        else:
            release_cases(base, task, cases)


def release_cases(base, name, cases, *, allow_failure=False, keep_image=False):
    """Retire only the closed cases sharing this preparation. The caller holds the sampling lease."""
    u = base / "upstream"
    config = read(u / "target.json")
    check(u.resolve() == u and config["runtime_root"] == str(u / "runtime")
          and config["image_cache_root"] == str(u / "prepared-caches"), "unexpected upstream layout")
    receipts, layers, cache_keys = {}, [], set()
    for label, folder, digest in cases:
        result = read(folder / "result.json")
        clean(result)
        runtime = Path(result["runtime"])
        check(result["variant"] == "A" and result["backend"] == "agentenv-upstream"
              and label not in receipts and result["build_id"] == rollout.BUILDS["A"]
              and runtime.parent == u / "runtime/agentenv-upstream" and re.fullmatch("[a-f0-9]{16}", runtime.name),
              "unverified runtime")
        if result["status"] == "PASS":
            check(result["input_digest"] == digest and result["prepared_cache_verified"]
                  and result["graph_id"] == read(folder / "trajectory.json")["digest"], "wrong case digest")
        else:
            check(allow_failure and result["status"] == "FAIL" and result["rollout_started"]
                  and read(folder / "request.json")["workload"]["input_digest"] == digest, "unexpected failed case")
        layers.append(runtime)
        receipts[label] = identity(result)
        cache_keys.add((result["prepared_cache_key"], result["prepared_cache_root"]))
    (key, root), = cache_keys
    cache = Path(root)
    check(cache.parent == u / "prepared-caches/agentenv-upstream" and re.fullmatch("[a-f0-9]{64}", key)
          and cache.name.startswith(key[:16] + "-") and len(set(layers)) == len(receipts), "wrong prepared image")
    pointer = cache.parent / (key + ".json")
    check(pointer.resolve() == pointer, "foreign preparation pointer")
    prep = read(pointer)
    rollout.clean(prep["cleanup"])
    check(prep["root"] == root and prep == read(cache / "prepared.json")
          and prep["spec"]["backend"] == "agentenv-upstream", "unverified preparation")
    for directory in [*layers, cache]:
        idle(directory)
    owned = Counter((s.st_dev, s.st_ino) for d in [*layers, cache] for p in d.rglob("*")
                    if not p.is_symlink() and p.is_file() for s in [p.stat()])
    for entry in prep["files"]:
        payload = cache / entry["path"]
        stat = payload.stat()
        check(payload.resolve() == payload and payload.is_relative_to(cache)
              and stat.st_nlink == owned[entry["device"], entry["inode"]]
              and (stat.st_dev, stat.st_ino) == (entry["device"], entry["inode"]), "referenced image")
    records = u / "released"
    records.mkdir(mode=0o700, exist_ok=True)
    check(records.resolve() == records, "wrong release location")
    record = records / (name + ".json")
    with record.open("xb") as out:
        out.write(canonical(dict(prepared=prep, results=receipts)) + b"\n")
        out.flush()
        os.fsync(out.fileno())
    for directory in layers:
        shutil.rmtree(directory)
    if not keep_image:
        pointer.unlink()
        shutil.rmtree(cache)
