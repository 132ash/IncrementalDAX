"""Task-independent input contracts and immutable campaign configuration."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from common import ROOT, file_sha, inside, read_json, sha256
from deepseek_client import BASH_TOOL, DEFAULT_SYSTEM_PROMPT, PRICES, assert_no_secrets, endpoint_uri

DEFAULTS = dict(mode="independent", model="deepseek-flash", thinking="enabled", reasoning_effort="low",
    temperature=None, num_rollouts=8, max_steps=40, max_tool_output_bytes=4096, step_timeout_sec=180,
    max_completion_tokens=4096, concurrency=4, api_base="https://api.deepseek.com/v1", api_timeout_sec=180,
    max_retries=3, fanout_k=8, checkpoint_trigger="hotpath_ready", fork_steps=[6], depth_d=3,
    beam_width_b=2, steps_per_expand=8, backtrack_prob=.25, seed=0, allow_container_network=False,
    asset_mounts=[], off_peak_only=False, max_total_tokens=None, max_cost_usd=None)
RUNTIME_KEYS = {"concurrency", "max_total_tokens", "max_cost_usd", "off_peak_only", "api_timeout_sec", "max_retries"}


def digest_json(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value):
        raise ValueError("task, campaign and rollout identifiers must be safe single path components")
    assert_no_secrets(value)
    return value


def configure(profile=None, overrides=None):
    config = copy.deepcopy(DEFAULTS)
    config.update(read_json(profile) if isinstance(profile, (Path, str)) else (profile or {}))
    config.update(overrides or {})
    config.pop("schema_version", None)
    config["api_base"] = endpoint_uri(config["api_base"])
    if config["thinking"] == "enabled":
        config["temperature"] = None
        config.pop("temperature_schedule", None)
        config.pop("presence_penalty", None)
        config.pop("frequency_penalty", None)
    else:
        config["reasoning_effort"] = None
    from validate_workloads import schema_check
    schema_check(ROOT, "sampling_profile", config)
    if config["thinking"] == "enabled" and config["reasoning_effort"] is None:
        raise ValueError("Thinking mode requires an explicit reasoning_effort")
    if config["model"] not in PRICES and not config.get("pricing_per_million"):
        raise ValueError("custom model requires pricing_per_million for budget accounting")
    config.setdefault("pricing_per_million", copy.deepcopy(PRICES.get(config["model"])))
    if config.get("temperature_schedule") and len(config["temperature_schedule"]) != config["num_rollouts"]:
        raise ValueError("temperature_schedule must have num_rollouts entries")
    if config["mode"] == "continuation" and config["checkpoint_trigger"] == "step_points":
        if not config["fork_steps"] or max(config["fork_steps"]) >= config["max_steps"]:
            raise ValueError("fork_steps must lie strictly before max_steps")
    assert_no_secrets(config)
    return config


def task_contract(task, config, *, prompt_file=None, system_prompt_file=None, image=None,
                  verifier_cmd=None, hot_paths=None):
    task = Path(task).resolve()
    manifest = read_json(task / "manifest.json")
    if manifest["task_id"] != task.name:
        raise ValueError("task directory and manifest identity differ")
    identifier(task.name)
    live = manifest.get("live_sampling", {})
    prompt = None
    candidates = [Path(prompt_file)] if prompt_file else [task / "prompt.md"]
    if not prompt_file:
        candidates += [inside(task, live["prompt_file"])] if live.get("prompt_file") else []
        candidates += [task / "compat/prompt.md", task / "compat/instruction.md"]
    for candidate in candidates:
        if candidate.is_file():
            prompt = candidate.read_text()
            break
    if prompt is None and not prompt_file:
        for relative in manifest.get("metadata_refs", []):
            candidate = inside(task, relative)
            if candidate.suffix == ".json" and candidate.is_file():
                # Metadata is admitted only when tied to a local content lock.
                assets = read_json(task / "assets.lock.json").get("assets", [])
                if not any(a["sha256"] == file_sha(candidate) for a in assets):
                    continue
                data = read_json(candidate)
                for key in ("problem_statement", "instruction", "prompt"):
                    if isinstance(data.get(key), str) and data[key].strip():
                        prompt = data[key]
                        break
    if not prompt or not prompt.strip():
        raise ValueError("task prompt missing; add prompt.md or supply --prompt-file")
    system = Path(system_prompt_file).read_text() if system_prompt_file else DEFAULT_SYSTEM_PROMPT
    image_ref = image or manifest["image"].get("reference")
    if not image_ref:
        raise ValueError("task has no runnable image; supply --image with a locally built OCI image")
    if not image and manifest["image"]["digest_type"] in {"dockerfile", "build_recipe", "unresolved"}:
        raise ValueError("task pins a build recipe, not an OCI image; build it and supply --image")
    if not image and manifest["image"]["digest_type"] == "manifest" and "@sha256:" not in image_ref:
        image_ref = image_ref.split("@")[0] + "@" + manifest["image"]["digest"]
    oracle = read_json(task / "validator.json")
    command = verifier_cmd or live.get("verifier_cmd") or oracle.get("command") or oracle.get("rules", {}).get("command")
    if command is not None and not isinstance(command, str):
        raise ValueError("verifier command must be a shell string")
    paths = hot_paths if hot_paths is not None else manifest.get("incremental_layer_profile", [])
    if any(not p.startswith("/") or "\n" in p or "\x00" in p for p in paths):
        raise ValueError("hot paths must be absolute container paths")
    if config["mode"] == "continuation" and config["checkpoint_trigger"] == "hotpath_ready":
        if not paths and not config.get("checkpoint_probe_cmd"):
            raise ValueError("hotpath_ready needs declared hot paths or --checkpoint-probe-cmd")
    if config["checkpoint_trigger"] == "stage_boundary" and not config.get("checkpoint_probe_cmd"):
        raise ValueError("stage_boundary needs a task-configured --checkpoint-probe-cmd")
    contract = {"task_id": task.name, "image_ref": image_ref, "resources": manifest["resources"],
                "system_prompt": system, "task_prompt": prompt, "verifier_cmd": command, "hot_paths": paths,
                "system_prompt_sha256": sha256(system.encode()), "task_prompt_sha256": sha256(prompt.encode()),
                "tool_schema_sha256": digest_json(BASH_TOOL)}
    if not image and manifest["image"]["digest_type"] == "config":
        contract["expected_image_id"] = manifest["image"]["digest"]
    assert_no_secrets(contract)
    return contract


def policy_revision(contract, config):
    return digest_json([contract["image_digest"], config["model"], config["thinking"], config["reasoning_effort"],
        contract["system_prompt_sha256"], contract["task_prompt_sha256"], contract["tool_schema_sha256"], config["mode"]])
