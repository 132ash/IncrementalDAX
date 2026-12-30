"""Opt-in protocol fault test on four real A shells, without credentials or provider requests."""
import asyncio
from itertools import count
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import requests

from evaluation.workloads.common.sampling import agent_provider as api
from evaluation.workloads.common.sampling.request_queue import RequestQueue, sampling_lease
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.run import API_KEYS
from evaluation.workloads.tests.epcc_fixtures import reply, response
from evaluation.workloads.common.sampling.provenance import read, rollout
from evaluation.workloads.common.sampling import client_check as client

LABEL = "review-fixture"
FIRST = 'visits=$((${visits:-0}+1)); printf "%s\\n" "$visits" >> visits.txt'
SECOND = """if [ "$visits" = 1 ] && [ "$(cat visits.txt)" = 1 ] && [ ! -e rejected ]; then
cat > modules.py <<'PYTHON'
import json, sys
from xml.etree import ElementTree
nodes = ElementTree.parse("pom.xml").findall("./{*}modules/{*}module")
print(json.dumps([n.text.strip() for n in nodes if n.text.strip().startswith(sys.argv[1])]))
PYTHON
else false; fi"""
BAD = '{"action":"attempt","command":"touch rejected"}'
FAULTS = [BAD + "\n" + BAD, BAD + "\n<extra>", BAD[:-1] + ',"result":{}}', " "]


def fake_transport():
    serial, sequence, ready = count(), count(), asyncio.Event()

    async def send(self, fn, *args, **kwargs):
        if fn is requests.get:
            return response(data=dict(success=True, group_ratio={"default": 1}, data=[dict(
                model_name=api.BRANCH_MODEL, billing_mode="tiered_expr",
                billing_expr=api.BRANCH_PRICING[api.BRANCH_MODEL], enable_groups=["default"])]))
        check(fn is requests.post, "unexpected transport")
        turns = sum(m["role"] == "assistant" for m in kwargs["json"]["messages"])
        number = next(serial)
        if turns in (0, 2):
            data = reply(number, "inspect", FIRST) if turns == 0 else reply(number)
            data["choices"][0]["message"].pop("reasoning_content")
            if turns == 0:
                data["usage"].pop("completion_tokens_details")
            else:
                data["usage"]["completion_tokens_details"]["reasoning_tokens"] = 0
            return response(data=data)
        check(turns == 1, "wrong history length")
        data = reply(number, "attempt", SECOND)
        index = next(sequence)
        if index < len(FAULTS):
            if index == len(FAULTS)-1:
                ready.set()
            await asyncio.wait_for(ready.wait(), 60)
            data["choices"][0]["message"]["content"] = FAULTS[index]
        return response(data=data)
    return send


def verify(base):
    record = read(base / "fixture.json")
    archived = client.checked_transport(record["registration"])
    expected = design(archived=archived)
    # checked_transport already authenticated the historical or current VM input.
    expected["registration"]["input"] = record["registration"]["input"]
    if "feedback_rules_sha256" not in record["registration"]:
        expected["registration"].pop("feedback_rules_sha256", None)
    check(record == expected, "different fixture")
    totals = client.verify_sessions(base, set(), [], record["registration"], archived=archived)
    check(totals["tools"] == [2]*4 and totals["reviewed"] == totals["provider_unknown"] == 4
          and totals["provider_attempts"] == 16 and totals["provider_receipts"] == 12
          and totals["max_inflight"] == 4, "incomplete fault test")
    trace = read(base / "check/trajectory.json")
    for path in trace["waves"][0]["paths"]:
        tools = [op for op in path["ops"] if op["kind"] == "TOOL"]
        check([op["command"] for op in tools] == [FIRST, SECOND]
              and all(op["feedback"]["exit_code"] == 0 for op in tools), "lost or repeated operation")
    entries = rollout.rows(base / "check.jsonl")
    review, = [e for e in entries if e["event"] == "resume"]
    if not archived:
        check("reviewed_sha256" in review and totals["reasoning_receipts"] == 8, "missing checked review or usage")
        for turns in trace["turns"].values():
            first, _, last = [turn["inference"] for turn in turns]
            check(not first["reasoning_observed"] and first["reasoning_tokens"] is None
                  and not last["reasoning_observed"] and last["reasoning_tokens"] == 0, "changed reasoning reporting")
    print(json.dumps(dict(fixture=LABEL, response_format=totals["response_format"],
                          digest=totals["digest"], held=len(review["reservations"]),
                          tools=totals["tools"], verified=totals["verified"], review_ns=totals["review_ns"])))


def design(*, archived=None):
    reporting = {} if archived else dict(omit_reasoning_on_first=True, zero_reasoning_on_submit=True)
    return dict(purpose=LABEL, synthetic_responses=True, commands=[FIRST, SECOND], faults=FAULTS,
                registration=client.registration(archived=archived, protocol=None), **reporting)


def run(base):
    check(not any(os.environ.get(k) for k in API_KEYS), "remove credentials")
    check(base.is_absolute() and base.resolve(strict=True) == base and not base.stat().st_mode & 0o067,
          "expected private fixture directory")
    with patch.object(client, "LABEL", LABEL), sampling_lease() as state:
        if not (base / "fixture.json").exists():
            check(sys.stdin.isatty() and {p.name for p in base.iterdir()} == {"upstream"}
                  and (base / "upstream/target.json").is_file(), "expected interactive prepared fixture")
            with (base / "fixture.json").open("xb") as out:
                out.write(canonical(design()) + b"\n")
            try:
                with patch.object(api.AgentProvider, "_http", fake_transport()):
                    asyncio.run(client.collect(base, RequestQueue(state), "local-fixture-only",
                                               design()["registration"]))
            finally:
                if (base / "check/result.json").is_file():
                    digest = design()["registration"]["input"]["input_digest"]
                    client.release_cases(base, LABEL, [(LABEL, base / "check", digest)], allow_failure=True)
        verify(base)


if __name__ == "__main__":
    os.umask(0o077)
    run(Path(sys.argv[1]))
