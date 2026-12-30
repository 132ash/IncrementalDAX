"""A controlled factorial replay of the actual t4 compilation and smoke test.

Each bit elides an optional investigation, never a build, failure or verdict.
All positions use the verified module-tree numbering, starting at one.
"""
from copy import deepcopy

from evaluation.workloads.common.graphs.trie import expand, fold
from evaluation.workloads.runner.events import check, identity

PROFILE = "maven-t4-stages-v2"
BASE = "0e5e2053570605a1327f946eedf38a8eafb9fc984c933ebc2374a659b35a7ccc"
DONOR = "t4"
CHOICES = ((5,), (21,), (31,))


def steps(name):
    """The unmodified reference remains t4. All eight paths end with 32, 33, 34."""
    flags = int(name[1:]) ^ int(DONOR[1:])
    omitted = {step for i, group in enumerate(CHOICES) if flags & (1 << i) for step in group}
    return [i for i in range(1, 35) if i not in omitted]


def project(commands, name):
    """Keep persistent Bash line numbers, including its two dispatch lines per TOOL."""
    selected = []
    previous = 0
    for step in steps(name):
        skipped = commands[previous:step - 1]
        lines = sum(c.count("\n") + 2 for c in skipped)
        selected.append("\n" * lines + commands[step - 1])
        previous = step
    return selected


def plan(source):
    from .maven_prefix import _routes, _split, SHARED_STEPS

    check(source["digest"] == BASE, "the deep projection is specific to the audited Maven sample")
    routes = _routes(source)
    cut, commands = _split(routes[DONOR])
    check(len(commands) == 34 and cut == 5 and all(
        routes[DONOR][cut + i - 1 - SHARED_STEPS]["status"] == 0 for group in CHOICES for i in group
    ), "unexpected donor actions")
    return {name: project(commands, name) for name in routes}


def compile_paths(source, state, observed):
    """Use one complete, freshly verified donor as the source of exact raw op identities.

    The other cold A runs check the projections. They do not supply keys for
    prefix folding. In particular, normalized Maven log hashes never form keys.
    """
    from .maven_prefix import _routes, _split, _success, SHARED_STEPS

    commands = plan(source)
    route = _routes(source)[DONOR]
    cut, _ = _split(route)
    ops = [dict(kind="TOOL", role=role, stdin="", timeout=900, command=cmd,
                status=0, expected=identity(_success(state))) for cmd, role in
           zip(commands[DONOR][:SHARED_STEPS], ("prepare", "inspect", "prepare"), strict=True)]
    for i, old in enumerate(route[cut:], SHARED_STEPS):
        op = dict(old, command=commands[DONOR][i])
        if "replay_expected" in op:
            op["expected"] = observed[DONOR][i]["expected"]
        ops.append(op)
    paths = [dict(id=name, ops=[dict(deepcopy(ops[i - 1]), command=cmd)
                               for i, cmd in zip(steps(name), cmds, strict=True)])
             for name, cmds in commands.items()]
    waves = fold(paths)
    check(expand(waves) == paths and [len(w["paths"]) for w in waves] == [1, 2, 4, 8],
          "unexpected deep replay tree")
    return waves, {DONOR: cut}
