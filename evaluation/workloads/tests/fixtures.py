"""Reusable in-memory trajectories, guest responses and replay events."""
import asyncio
import json

import pytest

from evaluation.workloads.common.replay import replay
from evaluation.workloads.common.sampling import rollout
from evaluation.workloads.common.sampling.agent_provider import DEFAULT_MODEL, _price, branch_config
from evaluation.workloads.common.sampling.rollout import Rollout, WIDTHS
from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.engine import graph_id, observable, validate
from evaluation.workloads.runner.events import identity


class Provider:
    cfg = dict(branch_config(DEFAULT_MODEL), http_concurrency=4,
               max_completion_tokens=4096, decision_format="shell-v1")
    tokens = 1000000
    cost = 1

    def __init__(self, early=False):
        self.early = early

    async def decide(self, prompt, rid):
        name, n = rid.split("-")
        if self.early and n == "2":
            answer = {"submit": True}
        elif "optional previously executed" in prompt and name != "t7":
            answer = {"adopt": True}
        else:
            shared = name[1:].isdigit() and name.startswith("t") and n == "1" and name != "t7"
            answer = dict(role="inspect" if n == "1" or not name[1:].isdigit() else "attempt",
                          command="ls" if shared else "echo " + rid)
        return answer, dict(model=DEFAULT_MODEL, api="responses", request_id=rid, prompt_tokens=12,
                            completion_tokens=11, cache_hit_tokens=0, cache_write_tokens=0,
                            cost_usd=_price(DEFAULT_MODEL, 12, 11),
                            observed_wait_ns=1, response_sha256=identity(answer),
                            prompt_sha256=identity(prompt), provider_request_sha256=identity(rid))


class Path:
    def __init__(self, name, parent, events=None):
        self.name, self.parent = name, parent
        self.path = dict(id=name, parent=parent, save=None, ops=[])
        self.events = events

    async def operation(self, op):
        self.path["ops"].append(op)
        if self.events is not None:
            t = len(self.events)
            self.events.append(dict(kind=op["kind"], branch_id=self.name, exit_code=op.get("status"),
                                    feedback_id=op.get("replay_expected", op.get("expected")),
                                    start_ns=t, end_ns=t+1))

    async def exec(self, command, kind="TOOL"):
        out = json.dumps(dict(score=0, checks=dict(ok=False), passed=False))
        if kind == "ARTIFACT":
            out = "ABSENT\n"
        if command == "ls":
            out = "[INFO] Total time:  2.321 s\n[ERROR] failure\n"
        if command == "mvn -o compile":
            out = "9:2026-12-29T12:00:00.123Z pool-1-thread-1 TRACE Stopping\n"
        result = dict(exit_code=int(command == "ls"), stdout=out, stderr="", shell_state_id="a"*64,
                      stdout_truncated=False, stderr_truncated=False, timed_out=False, signal=None)
        await self.operation(dict(kind=kind, command=command, expected=identity(result), timeout=900,
                                  stdin="", feedback=result))
        return result


class Engine:
    events = None

    def __init__(self, strategy, task="maven"):
        self.graph = dict(schema=1, task=task, strategy=strategy, input=workload(task),
                          origin="epcc-tools", capacity=WIDTHS[strategy], waves=[])

    async def wave(self, jobs):
        paths = []
        for name, parent, work in jobs:
            p = Path(name, parent, self.events)
            await work(p)
            paths.append(p)
        return paths

    async def close_wave(self, paths, saves=(), release=()):
        for p in paths:
            if p.name in saves:
                p.path["save"] = p.name
        self.graph["waves"].append(dict(paths=[p.path for p in paths], release=list(release)))


def sample(strategy, early=False, *, provider=None, task="maven"):
    e = Engine("rollout-" + strategy, task)
    asyncio.run(Rollout(e.graph, provider or Provider(early))(e))
    e.graph["digest"] = graph_id(e.graph)
    return e.graph


class Playback(Engine):
    """Exercise the runner's scheduler on recorded actions without a backend."""
    wait, probe = "zero", None

    def __init__(self, graph):
        self.graph = graph
        self.events, self.at_barrier, self.closed = [], {}, []

    async def wave(self, jobs):
        paths = await super().wave(jobs)
        for p in paths:
            self.at_barrier[p.name] = [op["kind"] for op in p.path["ops"]]
        return paths

    async def close_wave(self, paths, saves, release):
        self.closed.append((saves, release))
        for p in paths:
            t = len(self.events)
            self.events.append(dict(kind="RETIRE", branch_id=p.name, start_ns=t, end_ns=t+1))


def reject(g):
    g["digest"] = graph_id(g)
    with pytest.raises(ValueError):
        validate(g)


def graph(task="c4"):
    return dict(task=task, protocol=rollout.PROTOCOL, digest="d"*64,
                limits=rollout.limits("rollout-bpo", protocol=rollout.PROTOCOL))


def response(stdout="", **fields):
    raw = dict(exit_code=0, timed_out=False, stdout=stdout, stderr="", stdout_truncated=False,
               stderr_truncated=False, shell_state_id="a"*64, subshell=False)
    raw.update(fields)
    return observable(raw, verbatim=True)


def operation(g, view, *, kind="TOOL"):
    op = dict(kind=kind, command="private", expected=identity(view), timeout=900, status=view["exit_code"])
    if kind == "TOOL":
        compared, rules = replay.comparison(g, view)
        if rules:
            op.update(replay_rules=rules, replay_expected=identity(compared))
    return op


def trace(i, *commands):
    def op(kind, command):
        return dict(kind=kind, command=command, timeout=900, status=0, expected=identity(command))

    return dict(id=f"t{i}", ops=[*(op("TOOL", x) for x in commands),
                               op("ARTIFACT", "digest"), op("VERIFY", "check")])


def clean_service():
    return dict(verified=True, credentials_removed=True, unexpected_vms=[], mounts=[], processes=[],
                errors=[], ublk=[], forced_stop=False, source_fds=[], unreleased_snapshot_count=0,
                unreleased_sandbox_handles=[])
