#!/usr/bin/env python3
"""Task-independent DeepSeek/Docker sampling with isolated, resumable campaigns."""
from __future__ import annotations

import copy
import fcntl
import json
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from common import (MAX_BYTES, ROOT, file_sha, inside, json_bytes, read_json, sequence_sha, sha256, write_bytes, write_json)
from container_driver import observation
from deepseek_client import SamplingPaused, assert_no_secrets
from live_config import RUNTIME_KEYS, digest_json, identifier, policy_revision
from live_records import atomic_raw, normalized_bytes, owned_usage, parse_live_raw, tool_commands


class Sampler:
    def __init__(self, task, campaign_id, config, contract, client, driver, *, artifact_root=None, resume=False, on_progress=None):
        self.task, self.campaign_id = Path(task).resolve(), identifier(campaign_id)
        self.config, self.contract, self.client, self.driver = config, contract, client, driver
        self.artifact_root = Path(artifact_root or self.task.parent.parent / ".artifacts").resolve()
        if ".artifacts" not in self.artifact_root.parts:
            raise ValueError("raw sampling data must reside under an ignored .artifacts directory")
        self.directory = self.artifact_root / "live_sampling" / self.task.name / campaign_id
        self.state_path = self.directory / "campaign.state.json"
        self.resume, self.records, self.lock = resume, {}, threading.RLock()
        self.stop = threading.Event()
        self.loaded_snapshots = set()
        self.state = None
        self.on_progress = on_progress

    def _save(self, raw):
        atomic_raw(self.directory / (raw["rollout_id"] + ".raw.json"), raw)
        with self.lock:
            self.records[raw["rollout_id"]] = raw

    def _state(self):
        atomic_raw(self.state_path, self.state)

    def _start(self, image):
        return self.driver.start(image, resources=self.contract["resources"],
            network_isolated=not self.config["allow_container_network"], asset_mounts=self.config["asset_mounts"])

    def _load_image(self, digest):
        with self.lock:
            return self._load_image_locked(digest)

    def _load_image_locked(self, digest):
        if digest == self.contract["image_digest"] or digest in self.loaded_snapshots:
            return digest
        archive = self.directory / "snapshots" / (digest.replace(":", "_") + ".tar")
        if archive.exists():
            locks = self.state.get("snapshot_archives", {})
            if locks.get(digest) != file_sha(archive):
                raise ValueError("resume snapshot archive hash differs")
            self.driver.load_snapshot(archive, digest)
        self.loaded_snapshots.add(digest)
        return digest

    def _new(self, rid, index, parent, target, generation, backtracked):
        messages = copy.deepcopy(parent["messages"]) if parent else [
            {"role": "system", "content": self.contract["system_prompt"]},
            {"role": "user", "content": self.contract["task_prompt"]}]
        raw = {"schema_version": "1.0", "campaign_id": self.campaign_id, "rollout_id": rid,
               "contract": self.contract, "config": self.config, "rollout_index": index,
               "initial_messages": copy.deepcopy(messages), "messages": messages,
               "turns": copy.deepcopy(parent["turns"]) if parent else [],
               "parent_rollout_id": parent["rollout_id"] if parent else None,
               "branch_step": self._steps(parent) if parent else 0, "generation_depth": generation,
               "backtracked": backtracked, "target_steps": target, "phase": "running", "terminal": False,
               "setup": copy.deepcopy(parent.get("setup")) if parent else None,
               "parent_checkpoint_image_digest": parent["checkpoint_image_digest"] if parent else None,
               "checkpoint_image_digest": None, "resume_image": None, "in_flight_call": None,
               "verifier_score": None, "verifier_passed": None, "verifier_basis": "not_run",
               "pruned_at_step": None, "created_at": datetime.now(timezone.utc).isoformat()}
        self._save(raw)
        return raw

    @staticmethod
    def _steps(raw):
        return sum(len(t["executions"]) for t in raw["turns"])

    def _probe_command(self, handle, command):
        digest = self.driver.checkpoint(handle)
        probe = self._start(digest)
        try:
            result = self.driver.execute(probe, command, self.config["step_timeout_sec"])
            return result["exit_code"] == 0
        finally:
            self.driver.remove(probe)
            # Snapshot may be content-identical to a retained checkpoint in mock drivers.
            if digest not in self.loaded_snapshots:
                self.driver.release_snapshot(digest)

    def _setup(self, raw, handle):
        if raw.get("setup") or not self.contract["hot_paths"]:
            return
        checks = self.driver.probe(handle, self.contract["hot_paths"])
        if checks and all(c["exists"] and c["size_bytes"] > 0 for c in checks):
            raw["setup"] = {"step": self._steps(raw), "checks": checks}
            self._save(raw)

    def _verify(self, raw, digest):
        if self.contract["verifier_cmd"]:
            verifier = self._start(digest)
            try:
                result = self.driver.execute(verifier, self.contract["verifier_cmd"], self.config["step_timeout_sec"])
                import base64
                text = base64.b64decode(result["stdout_b64"]).decode("utf-8", "replace").strip()
                try:
                    score = float(text)
                except ValueError:
                    score = float(result["exit_code"] == 0)
                if not 0 <= score <= 1:
                    raise ValueError("verifier score must be finite and between zero and one")
                if result["exit_code"] != 0 or result["timed_out"]:
                    score = 0.
                raw.update(verifier_score=score, verifier_passed=score == 1, verifier_basis="external_command",
                           verifier_execution=result)
            finally:
                self.driver.remove(verifier)
        else:
            results = [r for t in raw["turns"] for r in t["executions"]]
            success = sum(r["exit_code"] == 0 for r in results) / max(1, len(results))
            changed = any((r.get("workspace_dirty_files_hint") or 0) > 0 for r in results)
            score = .6 * success + .2 * changed + .2 * raw["terminal"]
            raw.update(verifier_score=score, verifier_passed=None, verifier_basis="progress_heuristic")

    def run_node(self, local_id, index, parent=None, target=None, generation=0, backtracked=False, trigger=False):
        rid = f"live__{self.campaign_id}__{local_id}"
        raw = self.records.get(rid)
        fresh = raw is None
        if raw and raw["phase"] in {"done", "checkpoint", "pruned"}:
            return raw
        if self.stop.is_set():
            raise SamplingPaused("campaign paused; remaining rollouts were not started")
        target = min(target or self.config["max_steps"], self.config["max_steps"])
        if raw is None:
            self.client.budget.check()
            raw = self._new(rid, index, parent, target, generation, backtracked)
        if raw.get("in_flight_call"):
            raise SamplingPaused("interrupted during a tool execution; refusing to execute an uncertain command twice")
        image = raw.get("resume_image") or raw["parent_checkpoint_image_digest"] or self.contract["image_digest"]
        handle = self._start(self._load_image(image))
        failed = True
        try:
            # Children re-probe the actual snapshot, rather than copying a validated flag.
            if fresh and parent and raw.get("setup"):
                checks = self.driver.probe(handle, self.contract["hot_paths"])
                if not checks or not all(c["exists"] and c["size_bytes"] > 0 for c in checks):
                    raise ValueError("child snapshot does not contain the setup hot paths")
                raw["setup"]["checks"] = checks
            while self._steps(raw) < target and not raw["terminal"]:
                turn = raw["turns"][-1] if raw["turns"] else None
                if turn and not tool_commands(turn["response"]):
                    raw["terminal"] = True
                    break
                pending = turn and len(turn["executions"]) < len(tool_commands(turn["response"]))
                if not pending:
                    if self.stop.is_set():
                        raise SamplingPaused("campaign paused; active rollout saved")
                    schedule = self.config.get("temperature_schedule")
                    temperature = schedule[index % len(schedule)] if schedule else self.config["temperature"]
                    result = self.client.complete(raw["messages"], temperature=temperature, rollout_id=rid)
                    turn = {**result, "owner_rollout_id": rid, "request_messages_sha256": digest_json(raw["messages"]),
                            "executions": []}
                    raw["turns"].append(turn)
                    raw["messages"].append(copy.deepcopy(result["response"]["choices"][0]["message"]))
                    self._save(raw)  # Journal a charged response before executing any of its calls.
                    if result.get("redacted"):
                        raise ValueError("sensitive API response was redacted; refusing to execute altered commands")
                    commands = tool_commands(turn["response"])
                    if not commands:
                        raw["terminal"] = True
                        break
                commands = tool_commands(turn["response"])
                while len(turn["executions"]) < len(commands) and self._steps(raw) < target:
                    ci = len(turn["executions"])
                    raw["in_flight_call"] = [len(raw["turns"]) - 1, ci]
                    self._save(raw)
                    result = self.driver.execute(handle, commands[ci], self.config["step_timeout_sec"])
                    turn["executions"].append(result)
                    raw["messages"].append({"role": "tool", "tool_call_id": turn["response"]["choices"][0]["message"]["tool_calls"][ci]["id"],
                                            "content": observation(result, self.config["max_tool_output_bytes"])})
                    raw["in_flight_call"] = None
                    self._save(raw)
                    self._setup(raw, handle)
                    if result["timed_out"]:
                        raw["terminal"] = True
                        break
                    if trigger:
                        ready = bool(raw["setup"]) if self.config["checkpoint_trigger"] == "hotpath_ready" else False
                        if self.config.get("checkpoint_probe_cmd"):
                            ready = self._probe_command(handle, self.config["checkpoint_probe_cmd"])
                        if ready:
                            target = self._steps(raw)
                            break
            digest = self.driver.checkpoint(handle)
            self.loaded_snapshots.add(digest)
            raw["checkpoint_image_digest"] = digest
            raw["resume_image"] = digest
            self._verify(raw, digest)
            raw["phase"] = "done" if raw["terminal"] or self._steps(raw) >= self.config["max_steps"] else "checkpoint"
            failed = False
            return raw
        except BaseException:
            self.stop.set()
            raw["phase"] = "paused"
            raise
        finally:
            try:
                if failed:
                    raw["phase"] = "paused"
                    raw["resume_image"] = self.driver.checkpoint(handle)
                    self.loaded_snapshots.add(raw["resume_image"])
                self._save(raw)
            finally:
                self.driver.remove(handle)
            if self.on_progress:
                totals = owned_usage([raw])
                self.on_progress({"rollout_id": rid, "status": raw["phase"], "steps": self._steps(raw),
                    "estimated_cost_usd": totals["estimated_cost_usd"],
                    "cache_hit_ratio": (totals["prompt_cache_hit_tokens"] / max(1, totals["prompt_tokens"]))
                    if totals["prompt_cache_hit_tokens"] is not None else None})

    def _parallel(self, specs):
        # Wait for every worker, even when one hits a budget/API stop; all must save.
        with ThreadPoolExecutor(max_workers=self.config["concurrency"]) as pool:
            futures = [pool.submit(self.run_node, **spec) for spec in specs]
            results, errors = [], []
            for future in futures:
                try:
                    results.append(future.result())
                except Exception as error:
                    errors.append(error)
            if errors:
                raise errors[0]
            return results

    def independent(self):
        self._parallel([dict(local_id=f"r{i:04d}", index=i) for i in range(self.config["num_rollouts"])])

    def continuation(self):
        trigger = self.config["checkpoint_trigger"] != "step_points"
        points = [self.config["max_steps"]] if trigger else sorted(self.config["fork_steps"])
        parent = None
        for n, point in enumerate(points):
            backbone = self.run_node(f"backbone{n:03d}", n, parent, point, generation=n, trigger=trigger)
            if self._steps(backbone) >= self.config["max_steps"] or backbone["terminal"]:
                # A final answer before the requested boundary is honest terminal data.
                break
            self._parallel([dict(local_id=f"fork{n:03d}_{i:03d}", index=i, parent=backbone, generation=n + 1)
                            for i in range(self.config["fanout_k"])])
            parent = backbone

    def beam_mcts(self):
        frontier = self.state.get("frontier", [None])
        ancestors = self.state.get("ancestors", [None])
        for generation in range(self.state.get("next_generation", 1), self.config["depth_d"] + 1):
            parents = list(frontier)
            backtrack = None
            rng = random.Random(self.config["seed"] + generation)
            pool = [r for r in ancestors if r not in parents and (r is None or
                    (not self.records[r]["terminal"] and self._steps(self.records[r]) < self.config["max_steps"]))]
            if pool and (rng.random() < self.config["backtrack_prob"] or self.state.get("regressed")):
                backtrack = rng.choice(pool)
                parents.append(backtrack)
            specs = []
            for pi, rid in enumerate(parents):
                parent = self.records[rid] if rid else None
                if parent and (parent["terminal"] or self._steps(parent) >= self.config["max_steps"]):
                    continue
                for ki in range(self.config["fanout_k"]):
                    specs.append(dict(local_id=f"g{generation:03d}_p{pi:03d}_k{ki:03d}",
                        index=pi * self.config["fanout_k"] + ki, parent=parent,
                        target=(self._steps(parent) if parent else 0) + self.config["steps_per_expand"],
                        generation=generation, backtracked=pi >= len(frontier)))
            if not specs:
                break
            children = self._parallel(specs)
            ranked = sorted(children, key=lambda r: (-(r["verifier_score"] or 0), r["rollout_id"]))
            keep = ranked[:self.config["beam_width_b"]]
            for raw in ranked[self.config["beam_width_b"]:]:
                raw["phase"] = "pruned"
                raw["pruned_at_step"] = self._steps(raw)
                self._save(raw)
                digest = raw["checkpoint_image_digest"]
                # Avoid releasing content-identical mock checkpoints retained elsewhere.
                retained = {self.records[r]["checkpoint_image_digest"] for r in ancestors if r}
                retained.update(r["checkpoint_image_digest"] for r in keep)
                if digest not in retained:
                    self.driver.release_snapshot(digest)
                    self.loaded_snapshots.discard(digest)
            compared = [r for r in children if r["parent_rollout_id"] is not None]
            self.state["regressed"] = bool(compared) and all((r["verifier_score"] or 0) <
                (self.records[r["parent_rollout_id"]]["verifier_score"] or 0) for r in compared)
            frontier = [r["rollout_id"] for r in keep]
            ancestors = list(dict.fromkeys(ancestors + frontier))
            self.state.update(frontier=frontier, ancestors=ancestors, next_generation=generation + 1)
            self._state()

    def _publish(self):
        lock_path = self.task.parent.parent / ".artifacts/live_sampling_locks" / (self.task.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as publication_lock:
            fcntl.flock(publication_lock, fcntl.LOCK_EX)
            self._publish_locked()

    def _publish_locked(self):
        from validate_workloads import schema_check
        provenance = read_json(self.task / "provenance.json")
        validator = read_json(self.task / "validator.json")
        entries = {p["rollout_id"]: p for p in provenance["trajectories"]}
        evidence = {e["rollout_id"]: e for e in validator.get("setup_evidence", [])}
        pending = {}
        models = {t["response"]["model"] for raw in self.records.values() for t in raw["turns"]}
        if len(models) > 1:
            raise ValueError("API model version changed within a campaign; artifacts were not published")
        for rid, raw in sorted(self.records.items()):
            steps, sidecar = parse_live_raw(raw)
            if not steps:
                continue  # A no-tool final answer is archived, never invented as a bash action.
            np = f"trajectories/normalized/{rid}.jsonl"
            tp = f"trajectories/live_timing/{rid}.timing.json"
            schedule = self.config.get("temperature_schedule")
            responses = [t["response"] for t in raw["turns"]]
            actual_models = {r["model"] for r in responses}
            if len(actual_models) != 1:
                raise ValueError("API model version changed within a rollout")
            params = {"campaign_id": self.campaign_id, "sampling_mode": self.config["mode"],
                "thinking": self.config["thinking"], "reasoning_effort": self.config["reasoning_effort"],
                "temperature": schedule[raw["rollout_index"] % len(schedule)] if schedule else self.config["temperature"],
                "rollout_index": raw["rollout_index"], "system_fingerprint": responses[-1].get("system_fingerprint"),
                "actual_model": next(iter(actual_models)), "max_steps": self.config["max_steps"],
                "max_tool_output_bytes": self.config["max_tool_output_bytes"],
                **{k: self.contract[k] for k in ("system_prompt_sha256", "task_prompt_sha256", "tool_schema_sha256")},
                "container_image_ref": self.contract["image_ref"], "container_image_digest": self.contract["image_digest"],
                "network_isolated": not self.config["allow_container_network"],
                **{k: raw[k] for k in ("parent_rollout_id", "branch_step", "checkpoint_image_digest",
                    "parent_checkpoint_image_digest", "generation_depth", "pruned_at_step", "verifier_score", "verifier_passed",
                    "verifier_basis", "backtracked")},
                "timing_sidecar_path": tp, "timing_sidecar_sha256": "", "initial_messages_sha256": digest_json(raw["initial_messages"]),
                "final_messages_sha256": digest_json(raw["messages"]),
                "status": {"done": "complete", "running": "paused"}.get(raw["phase"], raw["phase"]),
                "setup_step": raw["setup"]["step"] if raw.get("setup") else None,
                "hot_paths": self.contract["hot_paths"], "config_sha256": self.state["config_sha256"]}
            assert_no_secrets(steps); assert_no_secrets(sidecar); assert_no_secrets(params)
            for step in steps:
                schema_check(ROOT, "trajectory_step", step)
            schema_check(ROOT, "timing_sidecar", sidecar)
            pending[np] = normalized_bytes(steps)
            pending[tp] = json_bytes(sidecar)
            params["timing_sidecar_sha256"] = sha256(pending[tp])
            source_path = f"{self.task.name}/{self.campaign_id}/{rid}.raw.json"
            entries[rid] = {"rollout_id": rid, "split": "live_llm", "source_kind": "live_llm_sample",
                "repo_id": "live_llm/" + self.campaign_id, "revision": policy_revision(self.contract, self.config),
                "source_path": source_path, "source_url": self.config["api_base"], "model_name": self.config["model"],
                "sampling_params": params, "raw_sha256": file_sha(self.directory / (rid + ".raw.json")),
                "normalized_sha256": sha256(pending[np]), "sequence_sha256": sequence_sha(steps),
                "step_count": len(steps), "upstream_passed": raw["verifier_passed"], "fetched_at": raw["created_at"],
                "normalized_path": np, "parser": "live_deepseek_bash_v1", "raw_cache_key": "live_sampling/" + source_path,
                "source_files": [], "notes": ["Runtime filesystem and shell checkpoints; no process-memory checkpoint is claimed."]}
            if raw.get("setup"):
                receipt = {"schema_version": "1.0", "task_id": self.task.name, "rollout_id": rid,
                           "campaign_id": self.campaign_id, **raw["setup"]}
                rp = f"receipts/{self.campaign_id}/{rid}.setup_receipt.json"
                assert_no_secrets(receipt)
                pending[rp] = json_bytes(receipt)
                if len(pending[rp]) >= 4096:
                    raise ValueError("setup receipt must be smaller than 4 KiB")
                evidence[rid] = {"rollout_id": rid, "campaign_id": self.campaign_id, "step": receipt["step"],
                    "validated": True, "receipt_ref": rp, "receipt_sha256": sha256(pending[rp])}
        provenance["trajectories"] = list(entries.values())
        validator["setup_evidence"] = list(evidence.values())
        schema_check(ROOT, "provenance", provenance)
        pending["provenance.json"] = json_bytes(provenance)
        pending["validator.json"] = json_bytes(validator)
        # Preflight the complete publication batch before changing task files.
        for data in pending.values():
            if len(data) >= MAX_BYTES:
                raise ValueError("live publication exceeds the 950 KiB file limit; raw journals were retained")
            assert_no_secrets(data.decode())
        # Existing public/legacy entry order and values are preserved.
        for relative, data in pending.items():
            write_bytes(self.task / relative, data)
        from live_topologies import build_live_task, update_live_summary
        build_live_task(self.task, self.campaign_id)
        update_live_summary(self.task)

    def run(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "campaign.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("campaign is already being sampled") from None
            return self._run_locked()

    def _run_locked(self):
        image = self.contract["image_ref"]
        if self.resume and self.state_path.exists():
            image = read_json(self.state_path)["contract"]["image_digest"]
        self.contract["image_digest"] = self.driver.inspect_image(image)
        if self.contract.get("expected_image_id") and self.contract["expected_image_id"] != self.contract["image_digest"]:
            raise ValueError("local image differs from the task's pinned config digest")
        config_hash = digest_json({k: v for k, v in self.config.items() if k not in RUNTIME_KEYS})
        if self.state_path.exists():
            if not self.resume:
                raise ValueError("campaign already exists; use --resume with the same policy")
            self.state = read_json(self.state_path)
            if self.state["config_sha256"] != config_hash or self.state["contract"] != self.contract:
                raise ValueError("resume cannot change a campaign's prompt, image or sampling policy")
            self.records = {p.stem.removesuffix(".raw"): read_json(p) for p in self.directory.glob("*.raw.json")}
            for rid, raw in self.records.items():
                if raw["rollout_id"] != rid or raw["campaign_id"] != self.campaign_id or raw["contract"] != self.contract:
                    raise ValueError("resume journal task/policy identity differs")
                if digest_json({k: v for k, v in raw["config"].items() if k not in RUNTIME_KEYS}) != config_hash:
                    raise ValueError("resume journal sampling policy differs")
                parse_live_raw(raw)
                parent = raw["parent_rollout_id"]
                if parent and (parent not in self.records or raw["initial_messages"] != self.records[parent]["messages"]):
                    raise ValueError("resume journal parent prompt/history differs")
            totals = owned_usage(self.records.values())
            self.client.budget.tokens, self.client.budget.cost = totals["total_tokens"], totals["estimated_cost_usd"]
        else:
            if self.resume:
                raise ValueError("no campaign state to resume")
            self.state = {"schema_version": "1.0", "campaign_id": self.campaign_id, "config": self.config,
                          "config_sha256": config_hash, "contract": self.contract, "complete": False,
                          "snapshot_archives": {}}
            self._state()
        error = None
        try:
            if not self.state["complete"]:
                getattr(self, self.config["mode"])()
                self.state["complete"] = True
        except Exception as caught:
            error = caught
        finally:
            try:
                if not self.state["complete"]:
                    # Durable archives exist only for interrupted campaigns; normal runs
                    # keep snapshots in Docker and remove all temporary images on exit.
                    needed = {r.get("resume_image") for r in self.records.values() if r["phase"] != "pruned"}
                    for digest in sorted(needed - {None}):
                        if digest not in self.loaded_snapshots:
                            continue
                        archive = self.directory / "snapshots" / (digest.replace(":", "_") + ".tar")
                        self.driver.save_snapshot(digest, archive)
                        self.state["snapshot_archives"][digest] = file_sha(archive)
                self._state()
                self._publish()
                totals = owned_usage(self.records.values())
                totals.update(complete=self.state["complete"], rollouts=len(self.records),
                    cache_hit_ratio=(totals["prompt_cache_hit_tokens"] / max(1, totals["prompt_tokens"]))
                    if totals["prompt_cache_hit_tokens"] is not None else None,
                    empty_rollouts=sum(not self._steps(r) for r in self.records.values()))
                atomic_raw(self.directory / "cost_summary.json", totals)
            finally:
                self.driver.close()
            if self.state["complete"]:
                for path in (self.directory / "snapshots").glob("*.tar"):
                    path.unlink()
        if error:
            raise error
        return totals
