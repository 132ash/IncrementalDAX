"""Offline TVCache replay for complete traces from a single frozen input."""

from copy import deepcopy

from evaluation.workloads.runner.events import canonical, check


def fold(paths):
    """Share exact action/observation prefixes, retaining logical trace multiplicity.

    WAIT belongs to sampling. Every other field, including the feedback digest
    and shell state it covers, participates in the key. Children are local to
    a prefix so reconverging commands never join unrelated sandbox states.
    """
    roots, seen = {}, set()
    for path in sorted(paths, key=lambda p: p["id"]):
        name = path["id"]
        check(name not in seen, "duplicate logical trace")
        seen.add(name)
        ops = [o for o in path["ops"] if o["kind"] != "WAIT"]
        verdict = [o["kind"] for o in ops if o["kind"] in ("ARTIFACT", "VERIFY")]
        check(verdict == [o["kind"] for o in ops[-2:]] == ["ARTIFACT", "VERIFY"],
              "incomplete TVCache trace")
        children = roots
        for op in ops:
            check(op["kind"] in ("TOOL", "SCORE", "ARTIFACT", "VERIFY")
                  and op.get("command") and op.get("timeout") and op.get("expected"),
                  "incomplete replay operation")
            _, traces, children = children.setdefault(canonical(op), (op, [], {}))
            traces.append(name)
    check(roots, "no logical traces")

    # Execute maximal non-branching segments. At the next barrier, retire
    # each checkpoint once all its children have finished or sealed a new one.
    waves, frontier, number = [], [(None, roots)], 0
    while frontier:
        wave = dict(paths=[], release=[])
        following = []
        for parent, children in frontier:
            if parent is not None:
                wave["release"].append(parent)
            for op, traces, suffix in children.values():
                ops = [op]
                while len(suffix) == 1:
                    op, _, suffix = next(iter(suffix.values()))
                    ops.append(op)
                name = f"n{number}"
                number += 1
                wave["paths"].append(dict(id=name, parent=parent, save=name if suffix else None,
                                          ops=deepcopy(ops), traces=traces))
                if suffix:
                    following.append((name, suffix))
        waves.append(wave)
        frontier = following
    return waves


def expand(waves):
    """Recover every logical trace and check the canonical checkpoint schedule."""
    prefixes, paths = {None: []}, []
    for wave in waves:
        for path in wave["paths"]:
            check(path["parent"] in prefixes, "unknown prefix")
            ops = prefixes[path["parent"]] + path["ops"]
            if path["save"] is not None:
                prefixes[path["id"]] = ops
            else:
                paths.extend(dict(id=name, ops=deepcopy(ops)) for name in path["traces"])
    check(fold(paths) == waves, "inconsistent offline TVCache schedule")
    return sorted(paths, key=lambda p: p["id"])
