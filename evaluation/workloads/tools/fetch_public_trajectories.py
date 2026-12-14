#!/usr/bin/env python3
"""Fetch exact public task traces at immutable revisions; never synthesize a branch.

Downloaded payloads are kept outside versioned data. Successful downloads are
reused, interrupted downloads resume via HTTP Range, and an offline-only run
never opens a network connection. Raw logs are data, never executable code.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from urllib.parse import quote

from catalog import GROUPS, REPOLAUNCH, SWE, TERMINAL
from common import (ROOT, file_sha, inside, public_entries, read_json, refresh_registry,
                    sequence_sha, sha256, task_dirs, task_parser, write_json, write_jsonl)
from parsers import parse_file

HF_SOURCES = [
    ("SWE-Gym/OpenHands-Sampled-Trajectories", SWE),
    ("SWE-bench/SWE-smith-trajectories", SWE),
    ("togethercomputer/CoderForge-Preview-32B-SWE-Bench-Verified-Evaluation-trajectories", SWE),
    ("JetBrains-Research/SWE-TaskFlow-SWE-Bench-Pro-Trajectories", SWE),
    ("hngl/swebench-verified-sample-100-Qwen3-30B-eval", SWE),
    ("tarsur385/swebench-verified-trajectories", SWE),
    ("Lottolabs/terminal-bench-2.1-qwen3.8-27b-traces", TERMINAL),
    ("TberiusJunyao/T1-Terminal-Bench-2.1-Trajectories", TERMINAL),
    ("openguardrails/terminal-bench-2.1-deepseek-v4-flash-trajectories", TERMINAL),
    ("yoonholee/terminalbench-trajectories", TERMINAL),
    ("JetBrains-Research/EnvBench-trajectories", ["apache__logging-log4j2"]),
]
GH_SOURCES = [
    ("RyanShen30/AgentSandboxWorkloadResults", [t for g in GROUPS.values() for t in g]),
    ("SWE-bench-Live/RepoLaunch-trajectory-archive", REPOLAUNCH),
    ("SWE-bench/experiments", SWE),
    ("harbor-framework/terminal-bench-2-1", TERMINAL),
]
FIXED = {"RyanShen30/AgentSandboxWorkloadResults": "cbe767b2aa23ceb59875b1cb0a7a6141c749312a",
         "JetBrains-Research/EnvBench-trajectories": "4ffd02bed0f39fd87bffe3be7edf2440aba16cd1"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def source_rollout_id(repo, revision, source_path, parser):
    return "public-" + sha256(f"{repo}\n{revision}\n{source_path}\n{parser}".encode())[:16]


class Client:
    def __init__(self, cache, *, offline=False, hf_mirror="https://huggingface.co", timeout=25):
        self.cache = Path(cache)
        self.offline = offline
        self.hf_mirror = hf_mirror.rstrip("/")
        self.timeout = timeout

    def get(self, url, key, expected=None, *, max_bytes=512 * 1024 * 1024):
        path = inside(self.cache, key)
        if path.exists():
            if expected and file_sha(path) != expected:
                raise ValueError("cache SHA256 mismatch: " + key)
            return path
        if self.offline:
            raise FileNotFoundError("offline cache miss: " + key)
        import requests
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        for attempt in range(3):
            try:
                offset = part.stat().st_size if part.exists() else 0
                headers = {"User-Agent": "IncrementalDAX-workloads/1.0"}
                if offset:
                    headers["Range"] = f"bytes={offset}-"
                with requests.get(url, headers=headers, stream=True, timeout=(10, self.timeout)) as response:
                    response.raise_for_status()
                    resume = offset and response.status_code == 206
                    if resume and not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                        raise ValueError("invalid resume Content-Range")
                    length = int(response.headers.get("Content-Length", 0))
                    if length + (offset if resume else 0) > max_bytes:
                        raise ValueError("payload exceeds pinned fetch budget; use a local cache")
                    with part.open("ab" if resume else "wb") as stream:
                        for chunk in response.iter_content(256 * 1024):
                            stream.write(chunk)
                            if stream.tell() > max_bytes:
                                raise ValueError("payload exceeds fetch budget")
                if expected and file_sha(part) != expected:
                    part.unlink()
                    raise ValueError("download SHA256 mismatch: " + key)
                part.replace(path)
                return path
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise
                time.sleep(attempt + 1)

    def source_file(self, kind, repo, revision, source_path, expected=None):
        key = ("hf" if kind == "public_hf_dataset" else "github") + f"/{repo}/{revision}/{source_path}"
        url = (self.hf_mirror + "/datasets/" + repo + "/resolve/" if kind == "public_hf_dataset"
               else "https://raw.githubusercontent.com/" + repo + "/") + revision + "/" + quote(source_path, safe="/@")
        canonical = url.replace(self.hf_mirror + "/datasets/", "https://huggingface.co/datasets/", 1) if kind == "public_hf_dataset" else url
        return self.get(url, key, expected), key, canonical


def discover(client, root, kind, repo, pinned=None):
    name = repo.replace("/", "__") + ".json"
    # Accept the initial API inventory only when it agrees with the saved pin.
    initial = root / ".artifacts/discovery" / name
    if initial.exists():
        data = read_json(initial)
        if pinned and data.get("sha") != pinned:
            data = None
    else:
        data = None
    if data is None:
        if kind == "public_hf_dataset":
            url = client.hf_mirror + "/api/datasets/" + repo + ("/revision/" + pinned if pinned else "")
        else:
            url = f"https://api.github.com/repos/{repo}/git/trees/{pinned or 'HEAD'}?recursive=1"
        data = read_json(client.get(url, "inventories/" + repo + "/" + (pinned or "initial") + ".json"))
    if data.get("truncated"):
        raise ValueError("truncated GitHub tree; cannot claim complete task coverage")
    revision = data["sha"]
    if pinned and revision != pinned:
        raise ValueError("source revision mismatch")
    files = [s["rfilename"] for s in data.get("siblings", [])] if kind == "public_hf_dataset" else [s["path"] for s in data["tree"] if s["type"] == "blob"]
    cached_inventory = inside(client.cache, f"inventories/{repo}/{revision}.json")
    if not cached_inventory.exists():
        cached_inventory.parent.mkdir(parents=True, exist_ok=True)
        cached_inventory.write_text(json.dumps(data))  # cache payloads are not Git artifacts
    return revision, sorted(files)


def lock_asset(task, path, key, url, kind="raw_trajectory"):
    lockpath = task / "assets.lock.json"
    lock = read_json(lockpath)
    entry = dict(kind=kind, cache_key=key, url=url, sha256=file_sha(path))
    existing = next((a for a in lock["assets"] if a["cache_key"] == key), None)
    if existing and existing["sha256"] != entry["sha256"]:
        raise ValueError("locked asset changed: " + key)
    if existing is None:
        lock["assets"].append(entry)
        lock["assets"].sort(key=lambda a: a["cache_key"])
        write_json(lockpath, lock)


def admit(task, client, kind, repo, revision, source_path, parser, *, passed=None, expected=None, max_trajectories=16):
    path, key, url = client.source_file(kind, repo, revision, source_path, expected)
    previous_asset = next((a for a in read_json(task / "assets.lock.json")["assets"] if a["cache_key"] == key), None)
    if previous_asset and file_sha(path) != previous_asset["sha256"]:
        raise ValueError("cached source no longer matches asset lock")
    steps, metadata = parse_file(path, parser)
    if metadata.get("task_id") and metadata["task_id"] != task.name:
        raise ValueError("raw trajectory belongs to a different task")
    digest = sequence_sha(steps)
    provenance = read_json(task / "provenance.json")
    duplicate = next((p for p in provenance["trajectories"] if p["split"] == "public_multi" and p["sequence_sha256"] == digest), None)
    if duplicate:
        if (duplicate["repo_id"], duplicate["revision"], duplicate["source_path"], duplicate["parser"]) == (repo, revision, source_path, parser):
            # Parser corrections may improve token accounting without changing
            # a single action. Re-normalize that same source, never create a trial.
            write_jsonl(task / duplicate["normalized_path"], steps)
            duplicate["normalized_sha256"] = file_sha(task / duplicate["normalized_path"])
            duplicate["notes"] = metadata["notes"]
            duplicate["upstream_passed"] = metadata.get("upstream_passed", passed)
            write_json(task / "provenance.json", provenance)
        return False
    if len(public_entries(task)) >= max_trajectories:
        return False
    identifier = source_rollout_id(repo, revision, source_path, parser)
    normalized = "trajectories/normalized/" + identifier + ".jsonl"
    # Guard before changing provenance; a too-large normalized file is not
    # silently truncated. Raw input remains cached for a future parser update.
    write_jsonl(task / normalized, steps)
    lock_asset(task, path, key, url)
    provenance["trajectories"].append(dict(rollout_id=identifier, split="public_multi", source_kind=kind,
        repo_id=repo, revision=revision, source_path=source_path, source_url=url,
        model_name=metadata["model_name"], sampling_params=metadata["sampling_params"],
        raw_sha256=file_sha(path), normalized_sha256=file_sha(task / normalized), sequence_sha256=digest,
        step_count=len(steps), upstream_passed=metadata.get("upstream_passed", passed), fetched_at=now(), normalized_path=normalized,
        parser=parser, raw_cache_key=key, source_files=[], notes=metadata["notes"]))
    provenance["trajectories"].sort(key=lambda p: (p["split"], p["rollout_id"]))
    write_json(task / "provenance.json", provenance)
    return True


def record_attempt(task, repo, revision, status, message, matched=0, imported=0):
    path = task / "provenance.json"
    value = read_json(path)
    # Retain the most recent inventory result per source; reruns do not grow a
    # multi-megabyte audit log in the repository.
    entry = dict(repo_id=repo, revision=revision, status=status, message=message,
                 matched=matched, imported=imported, checked_at=now())
    previous = next((a for a in value["fetch_attempts"] if a["repo_id"] == repo), None)
    if previous and all(previous[k] == v for k, v in entry.items() if k != "checked_at"):
        return
    value["fetch_attempts"] = [a for a in value["fetch_attempts"] if a["repo_id"] != repo] + [entry]
    value["fetch_attempts"].sort(key=lambda a: a["repo_id"])
    write_json(path, value)


def candidates(repo, task, files):
    if repo.startswith("Lottolabs/"):
        return [(p, "omp_v1") for p in files if f"/traces/{task}/" in p and p.endswith("/omp.jsonl")]
    if repo.startswith("openguardrails/"):
        return [(p, "dsh_v1") for p in files if f"/{task}/" in p and p.endswith("/dsh-session.jsonl")]
    if repo == "JetBrains-Research/EnvBench-trajectories":
        snapshot = "apache__logging-log4j2@204d8251295dfa816b9b28d8d9cfaebab500f415.jsonl"
        return [(p, "envbench_v1") for p in files if p.startswith("jvm/") and p.endswith("/trajectories/" + snapshot)]
    if repo.startswith("hngl/"):
        return [(p, "atif_v1") for p in files if p.startswith(task + "__") and p.endswith("/agent/trajectory.json")]
    if repo.startswith("tarsur385/"):
        return [(p, "miniswe_v1") for p in files if p.endswith(f"/{task}/{task}.traj.json")]
    if repo == "SWE-bench-Live/RepoLaunch-trajectory-archive":
        return [(p, "repolaunch_v1") for p in files if p.endswith("/" + task + "/setup.log")]
    return []


def parquet_candidates(client, kind, repo, revision, files, task_ids):
    """Inspect identity columns in original pinned Parquet files, not a mutable viewer."""
    import pyarrow.parquet as pq
    from concurrent.futures import ThreadPoolExecutor
    spec = {
        "yoonholee/terminalbench-trajectories": ("task_name", "parquet_yoon_v1"),
        "SWE-Gym/OpenHands-Sampled-Trajectories": ("instance_id", "parquet_openhands_v1"),
        "togethercomputer/CoderForge-Preview-32B-SWE-Bench-Verified-Evaluation-trajectories": ("trajectory_id", "parquet_coderforge_v1"),
    }.get(repo)
    if spec is None:
        return None
    identity, format_name = spec
    paths = [p for p in files if p.endswith(".parquet")]
    result = {task: [] for task in task_ids}
    def inspect(source_path):
        path, _, _ = client.source_file(kind, repo, revision, source_path)
        matches = []
        cols = [identity]
        if format_name == "parquet_yoon_v1":
            cols += ["model", "reward", "steps", "agent"]
        index = 0
        for batch in pq.ParquetFile(path).iter_batches(columns=cols, batch_size=64):
            for row in batch.to_pylist():
                value = row[identity]
                task = value.rsplit("_run", 1)[0] if identity == "trajectory_id" else value
                if task in result and (format_name != "parquet_yoon_v1" or
                        (row["agent"] == "mini-swe-agent" and row["steps"] not in (None, "null", "[]", ""))):
                    bucket = (row.get("model", ""), str(row.get("reward")))
                    matches.append((task, source_path, f"{format_name}@{index}", bucket))
                index += 1
        return matches
    # Independent downloads; task mutation/admission remains sequential.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for matches in pool.map(inspect, paths):
            for task, source_path, parser, bucket in matches:
                result[task].append((source_path, parser, bucket))
    # Round-robin model/outcome buckets instead of selecting only successes or
    # taking the first model's entire block. Selection never changes actions.
    from collections import defaultdict
    from itertools import zip_longest
    for task, matches in result.items():
        buckets = defaultdict(list)
        for source_path, parser, bucket in matches:
            buckets[bucket].append((source_path, parser))
        result[task] = [item for row in zip_longest(*(buckets[k] for k in sorted(buckets))) for item in row if item is not None]
    return result


def official_metadata(task, client, kind, repo, rev, files):
    import tomllib
    prefix = "tasks/" + task.name + "/"
    selected = [p for p in files if p in {prefix + n for n in ("task.toml", "environment/Dockerfile", "instruction.md")} or p.startswith(prefix + "tests/")]
    for source_path in selected:
        path, key, url = client.source_file(kind, repo, rev, source_path)
        lock_asset(task, path, key, url, "official_task_definition")
        manifest = read_json(task / "manifest.json")
        if manifest["group"] != "C":
            continue
        if source_path.endswith("Dockerfile") and manifest["image"]["digest_type"] != "manifest":
            manifest["image"] = dict(reference=url, digest="sha256:" + file_sha(path), digest_type="dockerfile",
                                     scope="Pinned official Dockerfile bytes; build required, not an OCI image digest")
        if source_path.endswith("task.toml"):
            env = tomllib.loads(path.read_text()).get("environment", {})
            manifest["resources"] = dict(memory_mib=env.get("memory_mb", 8192), vcpus=env.get("cpus", 2),
                disk_gib_hint=max(1, (env.get("storage_mb", 10240) + 1023) // 1024), basis="pinned official task.toml [environment]")
        write_json(task / "manifest.json", manifest)
    manifest = read_json(task / "manifest.json")
    if manifest["group"] == "C":
        lock = read_json(task / "assets.lock.json")
        lock["image"] = manifest["image"]
        write_json(task / "assets.lock.json", lock)
        tests = [a for a in lock["assets"] if a["kind"] == "official_task_definition" and "/tests/" in a["cache_key"]]
        script = next((a for a in tests if a["cache_key"].endswith("/test.sh")), None)
        if script:
            text = inside(client.cache, script["cache_key"]).read_text()
            if "echo 1 > /logs/verifier/reward.txt" not in text or "echo 0 > /logs/verifier/reward.txt" not in text:
                raise ValueError("unrecognized official reward contract; inspect the pinned verifier")
            validator = read_json(task / "validator.json")
            validator.update(source_ref=script["url"], source_sha256=script["sha256"],
                rules={"kind": "official_task_tests", "entrypoint": ["bash", "/tests/test.sh"],
                       "test_assets": tests, "acceptance": {"path": "/logs/verifier/reward.txt", "content": "1\n"}},
                scope="Pinned official verifier contract, to be run inside the prepared task environment. Not executed by this integration; a zero shell exit alone is insufficient.")
            write_json(task / "validator.json", validator)


def repolaunch_metadata(task, client, repo, rev, source_path):
    kind = "public_github_repo"
    prefix = source_path.rsplit("/", 1)[0]
    manifest = read_json(task / "manifest.json")
    for filename in ("result.json", "instance.json"):
        path, key, url = client.source_file(kind, repo, rev, prefix + "/" + filename)
        lock_asset(task, path, key, url, "official_task_definition")
        data = read_json(path)
        if data.get("instance_id") != task.name:
            raise ValueError("RepoLaunch metadata identity differs")
        if filename == "instance.json":
            manifest["base_commit"] = data["base_commit"]
        elif manifest["group"] == "C" and manifest["image"]["digest_type"] != "manifest":
            manifest["image"] = dict(reference=url, digest="sha256:" + file_sha(path), digest_type="build_recipe",
                scope="Pinned official RepoLaunch result.json build recipe; published OCI tag " + data["docker_image"] + " was not anonymously pullable. Build/pin OCI before experiments.")
    write_json(task / "manifest.json", manifest)
    if manifest["group"] == "C":
        lock = read_json(task / "assets.lock.json")
        lock["image"] = manifest["image"]
        write_json(task / "assets.lock.json", lock)
        raw, key, url = client.source_file(kind, repo, rev, source_path)
        from parsers import parse_repolauch
        steps, _ = parse_repolauch(raw.read_bytes())
        validator = read_json(task / "validator.json")
        validator.update(source_ref=url, source_sha256=file_sha(raw),
            rules={"kind": "recorded_exit_vector", "expected_exit_codes": [s["expected_exit_code"] for s in steps],
                   "source_cache_key": key},
            scope="Exact setup.log command exit vector only; does not claim the issue is fixed or the full DuckDB suite passes.")
        write_json(task / "validator.json", validator)


def renormalize(task, client):
    provenance = read_json(task / "provenance.json")
    seen = set()
    obsolete = []
    for source in provenance["trajectories"]:
        if source["split"] != "public_multi":
            continue
        path, _, _ = client.source_file(source["source_kind"], source["repo_id"], source["revision"],
                                        source["source_path"], source["raw_sha256"])
        steps, metadata = parse_file(path, source["parser"])
        if metadata.get("task_id") and metadata["task_id"] != task.name:
            raise ValueError("raw trajectory identity differs")
        digest = sequence_sha(steps)
        if digest in seen:
            raise ValueError("parser correction produced duplicate sequences; review before admission")
        seen.add(digest)
        identifier = source_rollout_id(source["repo_id"], source["revision"], source["source_path"], source["parser"])
        if identifier != source["rollout_id"]:
            evidence = read_json(task / "validator.json").get("setup_evidence", [])
            if any(e["rollout_id"] == source["rollout_id"] for e in evidence):
                raise ValueError("rollout ID migration requires review of its runtime receipt")
            obsolete.append(task / source["normalized_path"])
            source.update(rollout_id=identifier, normalized_path="trajectories/normalized/" + identifier + ".jsonl")
        write_jsonl(task / source["normalized_path"], steps)
        source.update(normalized_sha256=file_sha(task / source["normalized_path"]), sequence_sha256=digest,
                      step_count=len(steps), model_name=metadata["model_name"], sampling_params=metadata["sampling_params"],
                      notes=metadata["notes"], upstream_passed=metadata.get("upstream_passed", source["upstream_passed"]))
    provenance["trajectories"].sort(key=lambda p: (p["split"], p["rollout_id"]))
    write_json(task / "provenance.json", provenance)
    referenced = {task / p["normalized_path"] for p in provenance["trajectories"]}
    for old_path in obsolete:
        if old_path not in referenced:
            old_path.unlink()


def fetch(args):
    client = Client(args.local_cache_dir, offline=args.offline_only, hf_mirror=args.hf_mirror, timeout=args.timeout)
    tasks = task_dirs(args)
    if args.renormalize:
        from build_topologies import build_task
        for task in tasks:
            renormalize(task, client)
            build_task(task)
        refresh_registry(args.root)
        return
    lockpath = args.root / "sources.lock.json"
    lock = read_json(lockpath) if lockpath.exists() else dict(schema_version="1.0", sources=[])
    pins = {s["repo_id"]: s["revision"] for s in lock["sources"]}
    for kind, sources in (("public_hf_dataset", HF_SOURCES), ("public_github_repo", GH_SOURCES)):
        for repo, identities in sources:
            selected = [t for t in tasks if t.name in identities]
            if not selected or (args.source and repo not in args.source):
                continue
            print("Source:", repo, flush=True)
            try:
                rev, files = discover(client, args.root, kind, repo, pins.get(repo) or FIXED.get(repo))
                pin = dict(repo_id=repo, source_kind=kind, revision=rev)
                lock["sources"] = sorted([s for s in lock["sources"] if s["repo_id"] != repo] + [pin], key=lambda s: s["repo_id"])
                write_json(lockpath, lock)
            except Exception as error:
                for task in selected:
                    record_attempt(task, repo, pins.get(repo) or FIXED.get(repo), "unavailable", str(error))
                print("  unavailable:", str(error), flush=True)
                continue
            try:
                parquet = parquet_candidates(client, kind, repo, rev, files, [t.name for t in selected])
            except Exception as error:
                for task in selected:
                    record_attempt(task, repo, rev, "unavailable", "Parquet identity lookup failed: " + str(error))
                print("  Parquet lookup failed:", str(error), flush=True)
                continue
            for task in selected:
                if repo == "harbor-framework/terminal-bench-2-1":
                    try:
                        official_metadata(task, client, kind, repo, rev, files)
                        record_attempt(task, repo, rev, "ok", "Official task definitions locked; these are not agent trajectories.")
                    except Exception as error:
                        record_attempt(task, repo, rev, "unavailable", str(error))
                    continue
                if repo == "RyanShen30/AgentSandboxWorkloadResults":
                    # Keep adapted replays for compatibility. Their underlying
                    # HF/RepoLaunch sources are fetched independently above.
                    path = f"experiments/container-screening/workloads/{task.name}/provenance.json"
                    if path in files:
                        try:
                            cached, key, url = client.source_file(kind, repo, rev, path)
                            lock_asset(task, cached, key, url, "asb_upstream_provenance")
                            record_attempt(task, repo, rev, "ok", "Upstream provenance locked. Adapted ASB replay scripts excluded from public_multi; original logs fetched from the cited repositories.")
                        except Exception as error:
                            record_attempt(task, repo, rev, "unavailable", str(error))
                    else:
                        record_attempt(task, repo, rev, "no_exact_match", "No provenance for this exact task in the pinned archive.")
                    continue
                matches = parquet[task.name] if parquet is not None else candidates(repo, task.name, files)
                errors, imported = [], 0
                for source_path, parser in matches:
                    if len(public_entries(task)) >= args.max_trajectories:
                        break
                    try:
                        if repo == "SWE-bench-Live/RepoLaunch-trajectory-archive":
                            repolaunch_metadata(task, client, repo, rev, source_path)
                        imported += admit(task, client, kind, repo, rev, source_path, parser, max_trajectories=args.max_trajectories)
                    except Exception as error:
                        errors.append(source_path + ": " + str(error))
                status = "partial" if errors else "ok" if matches else "unsupported_format" if parquet is None and any(p.endswith(".parquet") for p in files) else "no_exact_match"
                message = "\n".join(errors) if errors else "Exact task paths checked; command-sequence duplicates are counted once."
                if status == "unsupported_format":
                    message = "Parquet-only inventory requires row-level exact identity lookup; no filename-level identity claim is made."
                if repo == "SWE-bench/experiments" and not matches:
                    message = "Pinned repository contains submission metadata; trajectory artifacts live in submission asset repositories/S3, not trajs files in this tree."
                record_attempt(task, repo, rev, status, message, len(matches), imported)
                print(f"  {task.name}: {len(matches)} candidates, {imported} added, {len(errors)} errors", flush=True)
    from build_topologies import build_task
    for task in tasks:
        build_task(task)
    refresh_registry(args.root)


if __name__ == "__main__":
    parser = task_parser(__doc__)
    parser.add_argument("--local-cache-dir", type=Path, default=ROOT / ".artifacts/public")
    parser.add_argument("--hf-mirror", default="https://huggingface.co")
    parser.add_argument("--offline-only", action="store_true")
    parser.add_argument("--source", action="append", help="restrict to an exact repository ID")
    parser.add_argument("--timeout", type=int, default=25)
    parser.add_argument("--max-trajectories", type=int, default=16)
    parser.add_argument("--renormalize", action="store_true", help="reparse existing locked raw inputs without discovering or adding trials")
    args = parser.parse_args()
    if args.max_trajectories < 1:
        parser.error("--max-trajectories must be positive")
    fetch(args)
