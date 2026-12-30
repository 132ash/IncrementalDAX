"""Sample only on upstream A. Conversations and provider credentials never enter graphs."""

import copy
import json
import os
from dataclasses import dataclass

from evaluation.workloads.runner.events import canonical, feedback, identity

from evaluation.archive.workloads import checks
from evaluation.workloads.runner.decisions import LONG_LIMIT, long_selection, select_long
from evaluation.workloads.runner.engine import LIMIT
from evaluation.workloads.inputs import NAMES, TASKS


def provider():
    from evaluation.workloads.isolation import isolate_service

    from evaluation.workloads.common.sampling.model_client import DEFAULT_PROFILE, LIMITS, Provider

    api = Provider(DEFAULT_PROFILE, LIMITS)
    api.enable_online(http_pool=isolate_service(8))
    os.environ.pop(api.key_variable)
    return api


def prefix(task):
    if task == "ruff":
        return [
            checks.CARGO,
            "printf '%s\\n' 'print(f\"{x = }\")' 'print(x = 1)' | target/debug/ruff check --isolated --preview --no-cache --select E251 -",
        ]
    if task == "django":
        return [
            "grep -nE 'class (IndexOperation|AddIndex|RemoveIndex|RenameIndex)|def reduce' django/db/migrations/operations/models.py",
            checks.REGRESSION[task],
        ]
    raise ValueError("unknown workload: " + task)


@dataclass
class Route:
    messages: list
    turn: int = 0
    done: str = ""


class Search:
    def __init__(self, api, task, strategy, size):
        self.api, self.task, self.strategy, self.size = api, task, strategy, size
        self.limit = {"pilot": 9, "bpo": 10, "patr": 13, "patr-long": LONG_LIMIT, "tvcache": 10}[strategy]

    def fresh(self):
        from evaluation.workloads.common.sampling.model_client import initial_messages

        if self.task == "ruff":
            prompt = (
                "Ruff reports E251 for a debug f-string in a function argument, e.g. "
                'print(f"{foo = }"). Fix this without losing ordinary keyword-argument '
                "diagnostics. Test the change in the checkout."
            )
        else:
            prompt = json.loads((TASKS / self.task / NAMES[self.task] / "prompt.json").read_bytes())[
                "problem_statement"
            ]
        guidance = (
            "Work offline, in /testbed. Use foreground commands only, no shell jobs, no timing, "
            "random paths, process ids, interactive commands, or installs. Use fixed numeric seeds. "
            "Keep output brief. Sort file lists. Avoid piping test commands through head. Use python from PATH. Use grep, sed and Python. Neither rg nor apply_patch is installed. Run one focused command per turn. "
            "Do not change directory persistently. Work within %d turns. " % self.limit
        )
        if self.task == "ruff":
            guidance += "Use cargo with -q --locked --offline and -p ruff_linter --lib for relevant tests. No rustfmt. "
        if self.strategy == "patr-long":
            guidance += (
                "Include regression coverage in the checkout for the false positive and real E251 "
                "violations. Check the project's existing fixtures and snapshot conventions. "
                "Keep the change focused. Finish as soon as the fix and tests are ready. "
            )
        if self.task == "django":
            guidance += "Use python tests/runtests.py migrations.test_optimizer --parallel 1. "
        return Route(initial_messages(prompt, guidance, prefix(self.task)))

    def log(self, engine, meta):
        with (engine.out / "provider.jsonl").open("ab") as f:
            f.write(canonical(meta) + b"\n")

    async def ask(self, p, route):
        from evaluation.workloads.common.sampling.model_client import assert_no_secrets, tool_result

        route.turn += 1
        rid = f"{p.name}-{route.turn}"
        reply = await self.api.decide(route.messages, rid, p.e.now)
        meta = reply.metadata
        self.log(p.e, meta)
        if meta["finish_reason"] not in ("stop", "tool_calls", "length"):
            # An ambiguous response is never converted to an invented tool.
            # Judge what actually ran, keep this route and its failure label.
            p.path["ops"].append(
                dict(
                    kind="WAIT",
                    ns=meta["observed_wait_ns"],
                    turn=route.turn,
                    request_id=rid,
                    error=meta["finish_reason"],
                )
            )
            route.done = meta["finish_reason"]
            return
        p.path["ops"].append(
            dict(
                kind="WAIT",
                ns=meta["observed_wait_ns"],
                turn=route.turn,
                request_id=rid,
                response=meta["response_id"],
            )
        )
        route.messages.extend(reply.items)
        results = []
        for cid, command in reply.calls:
            print(p.name, route.turn, command[:90], flush=True)
            result = await p.exec(command)
            results.append(result)
            p.path["ops"][-1].update(call_id=cid, turn=route.turn)
            content = feedback(result, LIMIT)
            assert_no_secrets(content)
            route.messages.append(tool_result(cid, content))
        if not reply.calls:
            route.done = meta["finish_reason"]
        elif route.turn >= self.limit:
            route.done = "turn_limit"
        p.path["history"] = identity(route.messages)
        return results

    async def advance(self, p, route, end):
        while route.turn < end and not route.done:
            await self.ask(p, route)
        if route.done:
            await self.finish(p, route)

    async def finish(self, p, route):
        p.path["terminal"] = route.done
        directory = dict(
            django="django/", ruff="crates/ruff_linter/src/"
        )[self.task]
        await p.exec(
            "cd /testbed && (set -o pipefail; git diff --no-ext-diff --no-textconv HEAD -- "
            + directory
            + " | sha256sum)",
            "ARTIFACT",
        )
        await p.exec(checks.final(self.task), "VERIFY")

    async def score(self, p):
        scores = []
        for command in checks.stage(self.task):
            result = await p.exec(command, "SCORE")
            scores.append(int(result["exit_code"] == 0))
        p.path["score"] = scores
        return sum(scores)

    async def bpo(self, e):
        cuts = [1, 2] if self.strategy == "pilot" else [1, 2, 4, 6]
        e.graph["cuts"] = cuts
        trunk = self.fresh()
        held = {}
        parent = None
        for stop in [*cuts, self.limit]:

            async def step(p):
                await self.advance(p, trunk, stop)
                if not trunk.done and (self.strategy == "pilot" or stop == 2):
                    await self.score(p)

            label = "trunk" + str(stop)
            paths = await e.wave([(label, parent, step)])
            await e.close_wave(paths, [] if trunk.done else [label])
            if trunk.done:
                break
            held[label] = copy.deepcopy(trunk)
            parent = label
        fanout = 1 if self.strategy == "pilot" else 3
        pending = [(label, i) for i in range(fanout) for label in held]
        while pending:
            wave, pending = pending[: self.size], pending[self.size :]

            async def solve(p):
                await self.advance(p, copy.deepcopy(held[p.parent]), self.limit)

            paths = await e.wave([(f"{label}-s{i}", label, solve) for label, i in wave])
            release = [k for k in held if k in e.handles and all(label != k for label, _ in pending)]
            await e.close_wave(paths, release=release)

    async def __call__(self, e):
        e.graph.update(provider=self.api.cfg, turn_limit=self.limit, opening=prefix(self.task))
        if self.strategy in ("pilot", "bpo"):
            await self.bpo(e)
        elif self.strategy in ("patr", "patr-long"):
            await self.patr(e)
        else:
            await self.tvcache(e)
        e.graph.update(tokens=self.api.tokens, estimated_usd=self.api.cost)

    async def patr(self, e):
        long = self.strategy == "patr-long"
        if long:
            rule = long_selection()
            trunk = self.fresh()

            async def opening(p):
                await self.advance(p, trunk, rule["prefix"])

            e.graph["selection"] = rule
            paths = await e.wave([("g0r0", None, opening)])
            await e.close_wave(paths, [] if trunk.done else ["g0r0"])
            if trunk.done:
                return
            todo = [("g0r0", copy.deepcopy(trunk)) for _ in range(4)]
        else:
            rule = dict(rounds=[4, 7, 10], minimum=1, expand=2, tie="path index")
            e.graph["selection"] = rule
            todo = [(None, self.fresh()) for _ in range(4)]
        for level, stop in enumerate([*rule["rounds"], self.limit], start=int(long)):
            if not todo:
                break

            async def run(p):
                route = routes[p.name]
                await self.advance(p, route, stop)
                if not route.done:
                    await self.score(p)

            routes = {f"g{level}r{i}": route for i, (_, route) in enumerate(todo)}
            parents = list(dict.fromkeys(k for k, _ in todo if k))
            paths = await e.wave([(key, item[0], run) for key, item in zip(routes, todo)])
            active = [p for p in paths if not routes[p.name].done]
            scores = [sum(p.path["score"]) for p in active]
            choices = select_long(scores) if long else select(scores, self.size)
            todo, save = [], []
            for p, n in zip(active, choices):
                p.path["decision"] = ["prune", "continue", "expand"][n]
                if n:
                    save.append(p.name)
                    todo.extend((p.name, copy.deepcopy(routes[p.name])) for _ in range(n))
                else:
                    routes[p.name].done = "pruned"
                    await self.finish(p, routes[p.name])
            await e.close_wave(paths, save, parents)

    async def tvcache(self, e):
        from evaluation.archive.workloads.online import batches

        await batches(self, e)


def select(scores, capacity):
    """Admit passing parents, then give the strongest one additional child each."""
    ranked = sorted((i for i, s in enumerate(scores) if s >= 1), key=lambda i: (-scores[i], i))
    strong = [i for i in ranked if scores[i] >= 2]
    extra = min(len(strong), max(0, capacity - 1), max(1, capacity // 3))
    children = [0] * len(scores)
    for i in ranked[: capacity - extra]:
        children[i] = 1
    for i in strong[:extra]:
        if children[i]:
            children[i] += 1
    return children
