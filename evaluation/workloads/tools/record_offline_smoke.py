"""Exercise the real upstream sampler with four fixed replies and no provider calls."""
import argparse
import asyncio
import json
from pathlib import Path
import sys

from common import REPO, ROOT, read_json
from model_client import Decision
from sampling import Sampler, budgets
from evaluation.rollout.backends import a_options, add_a_arguments, backend_options, UPSTREAM
from evaluation.rollout.events import identity, load_campaign
from evaluation.rollout.matrix import campaign_workload, host_identity, target_identity
from evaluation.rollout.runtime import resolve_target


class FixedReplies:
    """The controller generates fresh observations, costs no API tokens and never reads credentials."""
    cfg = dict(provider="fixture")
    cost = active = peak = 0
    indeterminate = False

    def __init__(self, events):
        self.commands = {e["payload"]["call_id"]: e["payload"]["command"]
                         for e in events if e["kind"] == "TOOL"}
        self.replies = {}
        # The sampler numbers branches from 1, the static fixture from 0.
        for e in events:
            if e["kind"] == "MODEL_WAIT":
                branch = int(e["branch_id"][1:]) + 1
                self.replies[f'g0-r{branch}-{e["turn_id"]}'] = e["payload"]

    async def decide(self, messages, request_id, now):
        template = self.replies.pop(request_id)
        calls = [(k, self.commands[k]) for k in template["call_ids"]]
        ready = now()
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(template["observed_wait_ns"] / 1e9)
        finally:
            self.active -= 1
        end = now()
        payload = dict(request_id=request_id, ready_ns=ready, decision_ns=end, observed_wait_ns=end-ready,
                       attempts=[], usage=None, finish_reason=template["finish_reason"],
                       call_ids=template["call_ids"], source="fixed_reply")
        return Decision(payload, [dict(role="assistant", calls=calls)], calls)


async def record(args):
    sys.path.insert(0, str(REPO / 'evaluation/AgentSandboxBench/scripts'))
    from evaluation_runtime import run_case

    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    options = read_json(args.target) if args.target else {}
    target = resolve_target(UPSTREAM, backend_options(options, UPSTREAM, args))
    meta, events = load_campaign(ROOT / "campaigns/offline-smoke/campaign.json")
    workload = campaign_workload(meta)
    for field in ("event_count", "events_file", "events_sha256", "sealed"):
        del meta[field]
    limits = budgets("setup-prefix", {**meta["budgets"], "group_size": 2})
    host = host_identity()
    meta.update(campaign_id="native-offline-smoke", budgets=limits, build_id=target["build_id"],
                sampling_config_id=target_identity(UPSTREAM, target, meta), host_id=identity(host))
    meta.update(sampling_a_settings=a_options(target), sampling_cold=target["drop_host_caches"])
    case = dict(**a_options(target), backend=UPSTREAM, build_id=target["build_id"], config_id=meta["sampling_config_id"],
                host_id=meta["host_id"], workload=meta["task_id"], monitor_profile="light")
    checks = {e["branch_id"]: e["payload"]["command"] for e in events if e["kind"] == "VERIFY"}
    contract = dict(prompt="Exercise native shell and descriptor inheritance.",
                    manifest=dict(execution=dict(uploads=[], setup_probe='[[ "$first" == alpha && -f sample ]]')),
                    verify=dict(command=f'if [[ -v next ]]; then {checks["r1"]}; else {checks["r2"]}; fi',
                                timeout=30))
    replies = FixedReplies(events)

    def engine(backend, policy):
        return Sampler(backend, meta, contract, replies, args.output)

    result = await run_case(case, workload, dict(mode="diagnostic"), target, args.output / "measurement",
                            engine_factory=engine)
    print(json.dumps({k: result.get(k) for k in ("status", "samples", "successes", "campaign", "error")}))
    return int(result["status"] != "PASS" or bool(replies.replies)
               or result["samples"] != 2 or result["successes"] != 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_a_arguments(parser)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    sys.exit(asyncio.run(record(parser.parse_args())))
