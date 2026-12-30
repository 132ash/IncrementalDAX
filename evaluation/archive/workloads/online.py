"""History-only TVCache. Serve deterministic tool outputs before acquiring a VM."""

import asyncio
from dataclasses import dataclass

from evaluation.workloads.runner.events import check, feedback, identity

from evaluation.workloads.runner.engine import LIMIT, observable
from evaluation.archive.workloads.search import prefix


@dataclass
class Entry:
    key: str
    command: str
    result: dict
    cost: int
    snapshot: str | None


class Cache:
    def __init__(self, initial, commands, slots, bytes_limit):
        self.initial, self.allowed = initial, tuple(commands)
        self.slots, self.limit = slots, bytes_limit
        self.entries = {}
        self.size = 0

    def lookup(self, state, commands):
        return self.entries.get((state, tuple(commands)))

    def remember(self, state, command, result, cost, snapshot):
        check(
            command in self.allowed
            and result.get("shell_state_id")
            and not result.get("timed_out")
            and not result.get("stdout_truncated")
            and not result.get("stderr_truncated"),
            "uncacheable output",
        )
        observed = observable(result)
        key = identity([state, command, observed])
        size = len(feedback(result, LIMIT).encode())
        pair = (state, (command,))
        check(pair not in self.entries and self.size + size <= self.limit, "cache budget")
        self.size += size
        self.entries[pair] = Entry(key, command, result, cost, snapshot)
        candidates = [x for x in self.entries.values() if x.snapshot]
        if len(candidates) > self.slots:
            evict = min(candidates, key=lambda x: x.cost)
            victim, evict.snapshot = evict.snapshot, None
            return victim

    def restore(self, hits):
        for i in reversed(range(len(hits))):
            if hits[i].snapshot:
                return hits[i].snapshot, hits[i + 1 :]
        return None, hits


async def batches(search, e):
    """The first arrival builds the guided prefix one observation at a time.

    Only the allowlisted opening is shared. An edit or unrecognized request
    leaves this trie permanently. All later commands run on private branches.
    """
    from evaluation.workloads.common.sampling.model_client import assert_no_secrets, tool_result

    commands = prefix(search.task)
    cache = Cache(e.graph["input"]["input_digest"], commands, slots=1, bytes_limit=65536)
    sizes = [min(4, search.size), search.size, search.size]
    e.graph["batches"] = sizes
    e.graph["cache"] = dict(slots=cache.slots, bytes_limit=cache.limit, policy="cumulative tool time")
    route = search.fresh()
    parent, state, total = None, cache.initial, 0
    for index, command in enumerate(commands):
        output = None

        async def opening(p):
            nonlocal output
            output = await search.ask(p, route)

        label = f"prefix{index}"
        paths = await e.wave([(label, parent, opening)])
        out = paths[0].path
        ops = [op for op in out["ops"] if op["kind"] == "TOOL"]
        check([o["command"] for o in ops] == [command] and not route.done, "non-deterministic opening")
        (result,) = output
        total += next(row["elapsed_ns"] for row in reversed(e.rows) if row["kind"] == "TOOL")
        evicted = cache.remember(state, command, result, total, label)
        state = cache.lookup(state, [command]).key
        out.update(cache_key=state, observed_cost_ns=total, evicted=evicted)
        parent = label
        await e.close_wave(paths, [label], [evicted] if evicted else [])

    async def arrival(name):
        active = search.fresh()
        state, hits, prelude, pending = cache.initial, [], [], []
        for _ in commands:
            active.turn += 1
            rid = f"{name}-{active.turn}"
            reply = await search.api.decide(active.messages, rid, e.now)
            meta = reply.metadata
            check(meta["finish_reason"] in ("stop", "tool_calls", "length"), meta["finish_reason"])
            search.log(e, meta)
            active.messages.extend(reply.items)
            entry = cache.lookup(state, [cmd for _, cmd in reply.calls])
            decision = dict(
                request_id=rid,
                ns=meta["observed_wait_ns"],
                response=meta["response_id"],
                commands=reply.calls,
                state=state,
                hit=entry.key if entry else None,
            )
            prelude.append(decision)
            if entry is None:
                pending = reply.calls
                if not pending:
                    active.done = meta["finish_reason"]
                break
            hits.append(entry)
            state = entry.key
            active.messages.append(tool_result(reply.calls[0][0], feedback(entry.result, LIMIT)))
        ancestor, redo = cache.restore(hits)

        async def explore(p):
            p.path["cached_turns"] = prelude
            for ent in redo:
                result = await p.exec(ent.command)
                check(observable(result) == observable(ent.result), "recomputed prefix diverged")
                p.path["ops"][-1]["recompute"] = ent.key
            for cid, command in pending:
                result = await p.exec(command)
                content = feedback(result, LIMIT)
                assert_no_secrets(content)
                active.messages.append(tool_result(cid, content))
            await search.advance(p, active, search.limit)

        return name, ancestor, explore

    async def continue_first(p):
        await search.advance(p, route, search.limit)

    for batch, size in enumerate(sizes):
        jobs = [("b0r0", parent, continue_first)] if not batch else []
        jobs.extend(await asyncio.gather(*(arrival(f"b{batch}r{i}") for i in range(len(jobs), size))))
        paths = await e.wave(jobs)
        e.current["batch"] = batch
        await e.close_wave(paths, release=list(e.handles) if batch + 1 == len(sizes) else [])
