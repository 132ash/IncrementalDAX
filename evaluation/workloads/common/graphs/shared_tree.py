"""Select a four-leaf TVCache tree from already audited, complete paths.

The caller binds source ids to actual submissions and one registered input.
Here only full frozen operations are used. An unfilled slot is a request for
new work, never a synthetic command, a shortened path or a replay operation.
"""
from bisect import bisect_right
from copy import deepcopy
from itertools import combinations, product

from evaluation.workloads.common.graphs import trie
from evaluation.workloads.common.graphs.tvcache_shape import (
    _action, _starts_execution, _successful_execution, measure,
)
from evaluation.workloads.runner.events import canonical, check, identity


class _Trace:
    def __init__(self, path, task):
        self.name = path["id"]
        self.ops = path["ops"]
        tools = self.ops[:-2]
        check(isinstance(self.name, str) and self.name and tools
              and [o["kind"] for o in self.ops[-2:]] == ["ARTIFACT", "VERIFY"]
              and all(o["kind"] == "TOOL" for o in tools)
              and all(o.get("command") and o.get("timeout") and o.get("expected")
                      and type(o.get("status")) is int for o in self.ops),
              "expected complete frozen TVCache source")
        if task == "c4":
            from evaluation.workloads.tasks.c4.frontier import validate_path
            validate_path(tools)
        self.keys = [canonical(o) for o in tools]
        # These signatures screen alternatives only. They are never keys for folding.
        self.actions = [_action(o, early=True) for o in tools]
        self.attempts = [_action(o) for o in tools]
        self.solution = tuple(a for a in self.attempts if a)
        self.early, self.deep = set(), set()
        started = executed = False
        for i, op in enumerate(tools):
            if i and not started and 3 * i <= len(tools):
                self.early.add(i)
            if executed and self.attempts[i] and 2 * i >= len(tools):
                # The current TOOL is the *successor*. Check the state before it.
                if task != "c4" or tools[i - 1]["c4_frontier"]["shards"]:
                    self.deep.add(i)
            if _starts_execution(task, op):
                started = True
                executed |= _successful_execution(task, op)


def _subsequence(left, right):
    rest = iter(a for a in right if a)
    return all(a in rest for a in left if a)


def _fork(a, b):
    """Return a positive exact TOOL prefix, excluding skip-only alternatives."""
    for i, (x, y) in enumerate(zip(a.keys, b.keys)):
        if x != y:
            left, right = a.actions[i:], b.actions[i:]
            if (i and left[0] and right[0] and left[0] != right[0]
                    and not _subsequence(left, right) and not _subsequence(right, left)):
                return i
            break
    return None


def irregular(waves):
    """Three nested binary forks, with all four leaves restored together."""
    if [len(w["paths"]) for w in waves] != [1, 1, 1, 4]:
        return False
    parents = [w["paths"][0] for w in waves[:3]]
    names = [p["id"] for p in parents]
    leaves = waves[-1]["paths"]
    return (len(set(names)) == 3 and all(not w["release"] for w in waves[:3])
            and waves[-1]["release"] == names
            and [p["save"] for p in parents] == names
            and [p["parent"] for p in parents] == [None, *names[:2]]
            and [len(p["traces"]) for p in parents] == [4, 3, 2]
            and [p["parent"] for p in leaves] == [*names, names[-1]]
            and all(p["save"] is None and len(p["traces"]) == 1 for p in leaves))


def fold(paths):
    """Keep all ancestors until the final wave. Never change an edge or its operations."""
    nodes = [p for w in trie.fold(paths) for p in w["paths"]]
    parents = [p for p in nodes if p["save"]]
    waves = [dict(paths=[p], release=[]) for p in parents]
    waves.append(dict(paths=[p for p in nodes if not p["save"]], release=[p["id"] for p in parents]))
    check(irregular(waves), "expected three nested TVCache forks and four concurrent leaves")
    return waves


def expand(waves):
    """Recover complete independent submissions, validating delayed releases and order."""
    check(irregular(waves), "invalid shared TVCache schedule")
    prefixes, paths = {None: []}, []
    for wave in waves:
        for node in wave["paths"]:
            ops = prefixes[node["parent"]] + node["ops"]
            if node["save"]:
                prefixes[node["id"]] = ops
            else:
                paths.append(dict(id=node["traces"][0], ops=deepcopy(ops)))
    check(fold(paths) == waves, "inconsistent shared TVCache schedule")
    return sorted(paths, key=lambda p: p["id"])


def _options(spine, others, tried):
    """Attach one complete sibling per depth to the same root-to-leaf path."""
    early, middle, deep = [], [], []
    for depth, other in others:
        if depth in other.early:
            early.append((depth, other))
        middle.append((depth, other))
        if (depth in spine.deep and depth in other.deep
                and spine.attempts[depth] != other.attempts[depth]):
            deep.append((depth, other))

    free = []
    for depth in range(1, len(spine.keys)):
        if not spine.actions[depth] or (depth in tried and identity(spine.ops[:depth]) in tried[depth]):
            continue
        free.append(depth)
        if depth in spine.early or any(d > depth and depth in r.early for d, r in others):
            early.append((depth, None))
        if depth in spine.deep:
            deep.append((depth, None))

    for (lo, first), (hi, last) in product(early, deep):
        if hi <= lo + 1:
            continue
        # The middle sibling can witness the early split even when the
        # two deepest paths finish too soon to supply that witness.
        witnessed = lo in spine.early or last is not None and lo in last.early
        for at, second in middle:
            if lo < at < hi and (witnessed or lo in second.early):
                yield (first, second, last), (lo, at, hi)
        # One new intermediate decision suffices. Avoid enumerating cubic
        # combinations of hypothetical cuts on long, unbranched trajectories.
        position = bisect_right(free, lo)
        if witnessed and position < len(free) and free[position] < hi:
            yield (first, None, last), (lo, free[position], hi)


def plan(paths, *, task="c4", attempts=()):
    """Return four source ids in t0..t3 order and their exact tree, or one request.

    A request inherits the first depth TOOLs of source (not the next decision).
    Its reason identifies the missing early, middle or deep split. A root has
    no source and starts a fresh independent solve. After all usable prefixes
    and the root have been tried, both sources and request are empty.
    """
    routes = sorted((_Trace(p, task) for p in paths), key=lambda r: r.name)
    check(len({r.name for r in routes}) == len(routes), "duplicate TVCache source")
    tried = {}
    for request in attempts:
        tried.setdefault(request["depth"], set()).add(request["prefix_digest"])
    forks = {}
    for a, b in combinations(routes, 2):
        depth = _fork(a, b)
        if depth:
            forks[a, b] = forks[b, a] = depth

    best, selected = (), None
    for spine in routes:
        others = [(forks[spine, r], r) for r in routes if (spine, r) in forks]
        for siblings, cuts in _options(spine, others, tried):
            group = [spine] + [r for r in siblings if r]
            if any((a, b) not in forks for a, b in combinations(group, 2)):
                continue
            # Prefer more real segments, then diverse solutions and observed
            # deep/early branches. Source id order breaks ties; no cost data.
            rank = (len(group), len({r.solution for r in group}), bool(siblings[2]), bool(siblings[0]))
            if rank > best:
                best, selected = rank, (spine, siblings, cuts)

    if selected is None:
        request = (None if 0 in tried else
                   dict(source=None, depth=0, reason="root", prefix_digest=identity([])))
    else:
        spine, siblings, cuts = selected
        if all(siblings):
            chosen = sorted([spine, *siblings], key=lambda r: r.name)
            traces = [dict(id=f"t{i}", ops=r.ops) for i, r in enumerate(chosen)]
            waves = fold(traces)
            shape = measure(waves, task=task)
            check(irregular(waves) and shape["meets_target"] and expand(waves) == traces,
                  "invalid four-leaf TVCache selection")
            shape["pairs_by_depth"] = {str(d): n for d, n in shape["pairs_by_depth"].items()}
            return dict(sources=[r.name for r in chosen], waves=waves, shape=shape, request=None)
        for i in (2, 0, 1):
            if siblings[i] is None:
                depth = cuts[i]
                request = dict(source=spine.name, depth=depth, reason=("early", "middle", "deep")[i],
                               prefix_digest=identity(spine.ops[:depth]))
                break
    return dict(sources=[], waves=[], shape=None, request=request)


def audit(paths, result, *, task="c4", attempts=()):
    """Recompute the choice including exact operations, feedback and provenance."""
    check(canonical(plan(paths, task=task, attempts=attempts)) == canonical(result),
          "changed shared TVCache selection")
