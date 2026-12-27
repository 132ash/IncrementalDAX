"""Check the link from a frozen decision receipt to the command on its branch."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from evaluation.workloads.runner import run
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.policy import graph_path


@pytest.mark.parametrize("field,reason", [
    ("model", "incomplete decision receipt"),
    ("prompt_sha256", "bad decision digest"),
    ("response_sha256", "wrong decision arguments"),
    ("provider_request_sha256", "duplicate requests"),
    ("wait", "missing inference time"),
    ("cost", "unaccounted cost"),
    ("command", "wrong exploration action"),
    ("status", "wrong exploration action"),
])
def test_rehash_cannot_hide_inconsistent_decision(field, reason):
    graph = json.loads(graph_path("c4-agent-bpo").read_bytes())
    first, second = graph["waves"][-1]["paths"][:2]
    meta = second["inference"]
    wait, tool = second["ops"][:2]
    if field == "wait":
        wait["ns"] += 1
    elif field == "cost":
        meta["cost_usd"] += 1
    elif field == "command":
        tool["command"] += " extra"
    elif field == "status":
        tool["status"] = 1
    elif field == "provider_request_sha256":
        meta[field] = first["inference"][field]
    else:
        meta[field] = "0" * 64 if field == "response_sha256" else "invalid"
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match=reason):
        validate(graph)


def test_xarray_agent_replay_requires_zero_wait_and_uses_agent_cap(monkeypatch):
    class ReachedPreflight(Exception):
        pass

    async def preflight(*args, **kwargs):
        raise ReachedPreflight

    monkeypatch.setattr(run, "ready", preflight)
    args = SimpleNamespace(replay=graph_path("xarray-agent-patr"), task="xarray", arm="S",
                           wait="recorded", cap=None, audit_release=False, first_wave=False,
                           trace_writers=False, trace_branches=False, trace_content=False,
                           trace_layout=False, trace_sources=False, target=None)
    with pytest.raises(ValueError, match="--wait zero"):
        asyncio.run(run.execute(args))
    args.wait = "zero"
    with pytest.raises(ReachedPreflight):
        asyncio.run(run.execute(args))
    assert args.cap == 12
