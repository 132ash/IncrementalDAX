"""Read canonical task directories and project the historical ASB adapter view."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / ".artifacts/public"


def load_tasks(directory=ROOT / "tasks"):
    result = {}
    for path in sorted(Path(directory).glob("*/manifest.json")):
        task = json.loads(path.read_text())
        name = task["task_id"]
        if name != path.parent.name or name in result:
            raise ValueError(f"task identity differs: {path}")
        result[name] = task
    if not result:
        raise ValueError("empty workload registry")
    return result


def adapter_spec(task):
    """The v1 registry serves only tasks with a historical ASB adapter."""
    task = Path(task)
    spec = json.loads((task / "manifest.json").read_text())
    compat = spec["compatibility"]
    if not compat.get("asb"):
        return None
    fields = ("task_id", "category", "tier")
    return {key: spec[key] for key in fields} | {
        "image": compat.get("historical_image", spec["image"]),
        "memory_mib": spec["resources"]["memory_mib"],
        "branch_type": compat["branch_type"],
        "setup_checkpoint_step": compat["asb_setup_checkpoint_step"],
        "incremental_layer_profile": spec["incremental_layer_profile"],
        "validator": json.loads((task / "validator.json").read_text())["rules"],
        "adapter": compat["asb"],
    }


def resolve_uploads(uploads, cache=None):
    """Translate frozen logical inputs into local files outside the timed loop."""
    root = Path(cache or PUBLIC).resolve()
    targets = set()
    result = []
    for upload in uploads:
        key, destination = upload["cache_key"], upload["destination"]
        source = (root / key).resolve()
        if Path(key).is_absolute() or not source.is_relative_to(root) or not source.is_file():
            raise ValueError(f"missing or invalid local input: {key}")
        if not re.fullmatch(r"/opt/asb-input/[A-Za-z0-9_][A-Za-z0-9_.-]*", destination) or destination in targets:
            raise ValueError(f"invalid or duplicate upload destination: {destination}")
        targets.add(destination)
        # The fetcher pins input content once. Avoid re-reading large databases
        # or weights on every collection/replay, especially before cold starts.
        if type(upload.get("bytes")) is not int or source.stat().st_size != upload["bytes"]:
            raise ValueError(f"local input size differs from frozen campaign: {key}")
        result.append({"source": str(source), "destination": destination})
    return result
