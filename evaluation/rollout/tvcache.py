"""Online per-group cache for explicitly replay-safe cold trajectories."""
from collections import Counter, OrderedDict, defaultdict
from .events import check, observation


def validate_cache_policy(policy, *, require_commands=True):
    """Only exact, predeclared commands may be shared in a live campaign."""
    check(isinstance(policy, dict) and policy.get("deterministic") is True,
          "a deterministic TVCache policy is required")
    if require_commands:
        check(set(policy) <= {"deterministic", "allowed_commands", "min_replay_ns", "max_outputs"},
              "unexpected TVCache option")
    commands = policy.get("allowed_commands")
    if require_commands or commands is not None:
        check(isinstance(commands, list) and commands and
              all(isinstance(c, str) and c.strip() and "\x00" not in c for c in commands) and
              len(set(commands)) == len(commands), "expected distinct TVCache allowed_commands")
    minimum, limit = policy.get("min_replay_ns", 0), policy.get("max_outputs", 256)
    check(type(limit) is int and limit > 0 and type(minimum) is int and minimum >= 0,
          "invalid cache policy")
    return policy


class ToolCache:
    """Never inspect the next event. Prefix keys include committed turn boundaries."""
    def __init__(self, replay):
        policy = replay.meta.get("cache_policy", {})
        check(replay.meta["strategy"] == "cold-grpo" and policy.get("deterministic") is True,
              "TVCache requires a declared deterministic cold group")
        validate_cache_policy(policy, require_commands=replay.meta.get("source") == "live_llm")
        self.allowed = frozenset(policy["allowed_commands"]) if "allowed_commands" in policy else None
        self.bypass = set()
        self.engine = replay
        self.backend = replay.backend
        self.limit = replay.meta["budgets"]["max_snapshots"]
        self.min_cost = policy.get("min_replay_ns", 0)
        self.max_outputs = policy.get("max_outputs", 256)
        self.paths = defaultdict(list)
        self.applied = defaultdict(int)
        self.cost = Counter()
        self.outputs = OrderedDict()
        self.snapshots = OrderedDict()
        self.saved_at = {}
        self.pins = Counter()
        self.dependencies = {}
        self.stats = Counter()
        self.saving = 0

    def decision(self, row):
        if self.engine.control is not None:
            return self.engine.control[row["event_id"]]
        return None

    async def release(self, key):
        handle, source = self.snapshots.pop(key)
        await self.backend.delete_snapshot(handle)
        self.engine.snapshot_life.append(dict(group_id=key[0], checkpoint_id=source, purpose="cache",
                                              start_ns=self.saved_at.pop(key), end_ns=self.engine.elapsed()))

    def prefix(self, key):
        return (key[0], tuple(None if entry is None else (entry[0]["command"], entry[0].get("timeout", 180))
                              for entry in self.paths[key]))

    async def materialize(self, key, row):
        path = self.paths[key]
        if key not in self.engine.vms:
            group, prefix = self.prefix(key)
            decision = self.decision(row)
            ancestor = next(((group, prefix[:i]) for i in range(len(path), 0, -1)
                             if path[i-1] is None and (group, prefix[:i]) in self.snapshots and
                             (decision is None or decision.get("restore_source") ==
                              self.snapshots[group, prefix[:i]][1])), None)
            if decision and "restore_source" in decision and not ancestor:
                raise ValueError("controlled restore source is unavailable")
            if ancestor:
                self.pins[ancestor] += 1
                try:
                    handle, source = self.snapshots[ancestor]
                    await self.engine.allocate(key, handle)
                    self.dependencies[key] = ancestor
                    self.snapshots.move_to_end(ancestor)
                    self.applied[key] = len(ancestor[1])
                    self.stats["restores"] += 1
                    row["restore_source"] = source
                finally:
                    if key not in self.dependencies:
                        self.pins[ancestor] -= 1
            else:
                await self.engine.allocate(key)
                self.stats["cold_starts"] += 1
        for entry in path[self.applied[key]:]:
            if entry is not None:
                command, previous, source = entry
                actual = await self.engine.command(key, command)
                self.stats["redo"] += 1
                row.setdefault("redo_sources", []).append(source)
                if observation(actual) != observation(previous):
                    from .replay import Divergence
                    raise Divergence("cache reconstruction changed feedback")
        self.applied[key] = len(path)

    async def tool(self, key, event, row):
        p = event["payload"]
        if self.allowed is not None and p["command"] not in self.allowed:
            self.bypass.add(key)
        if key in self.bypass:
            # Recreate any prior cache hits once, then keep this VM private.
            # A later matching command cannot undo unobserved state changes.
            await self.materialize(key, row)
            row.update(cache_hit=False, cache_bypass=True)
            self.stats["bypasses"] += 1
            return await self.engine.command(key, p)
        group, prefix = self.prefix(key)
        lookup = (group, prefix + ((p["command"], p.get("timeout", 180)),))
        decision = self.decision(row)
        row["cache_hit"] = lookup in self.outputs if decision is None else decision["cache_hit"]
        if row["cache_hit"]:
            if decision and (lookup not in self.outputs or self.outputs[lookup][1] != decision["hit_source"]):
                raise ValueError("controlled hit source is unavailable")
            self.stats["hits"] += 1
            self.outputs.move_to_end(lookup)
            result, source = self.outputs[lookup]
            row["hit_source"] = source
        else:
            await self.materialize(key, row)
            self.stats["misses"] += 1
            result = await self.engine.command(key, p)
            self.applied[key] += 1
            self.cost[key] += result.get("tool_wall_ns", 0)
            source = event["event_id"]
        self.paths[key].append((p, result, source))
        return result

    def accept(self, key, row, result):
        # Publish only after the normal replay check, without a second output digest.
        if row["cache_hit"] or row.get("cache_bypass"):
            return
        lookup = self.prefix(key)
        self.outputs[lookup] = (result, row["event_id"])
        self.outputs.move_to_end(lookup)
        if len(self.outputs) > self.max_outputs:
            self.outputs.popitem(last=False)
            self.stats["output_evictions"] += 1

    async def commit(self, key, payload, row):
        if key in self.bypass:
            return
        path = self.paths[key]
        current = key in self.engine.vms and self.applied[key] == len(path)
        path.append(None)
        prefix = self.prefix(key)
        decision = self.decision(row)
        selected = self.cost[key] >= self.min_cost if decision is None else decision.get("captured")
        if not (current and self.limit and payload["continuable"] and selected and prefix not in self.snapshots):
            return
        if len(self.snapshots) + self.saving >= self.limit:
            victim = next((k for k in self.snapshots if not self.pins[k]), None)
            if victim is None:
                return
            self.saving += 1
            try:
                await self.release(victim)
                self.stats["evictions"] += 1
            finally:
                self.saving -= 1
        if len(self.snapshots) + self.saving >= self.limit:
            return
        self.saving += 1
        try:
            handle = await self.backend.snapshot(self.engine.vms[key])
            if prefix in self.snapshots:
                await self.backend.delete_snapshot(handle)
                self.stats["redundant_captures"] += 1
            else:
                self.snapshots[prefix] = (handle, row["event_id"])
                self.saved_at[prefix] = self.engine.elapsed()
                row["captured"] = True
                self.stats["captures"] += 1
            self.cost[key] = 0
        finally:
            self.saving -= 1

    def retire(self, key):
        self.bypass.discard(key)
        ancestor = self.dependencies.pop(key, None)
        if ancestor:
            self.pins[ancestor] -= 1
        self.paths.pop(key, None)
        self.applied.pop(key, None)
        self.cost.pop(key, None)

    async def close(self):
        for key in reversed(list(self.snapshots)):
            try:
                await self.release(key)
            except Exception as exc:
                self.engine.cleanup_errors.append(str(exc))
