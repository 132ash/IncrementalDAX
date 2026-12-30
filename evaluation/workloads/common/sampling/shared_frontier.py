"""Pure decisions on complete, inherited TOOL histories, online and at audit."""
from evaluation.workloads.runner.events import check
from evaluation.workloads.tasks.c4 import frontier as c4
from evaluation.workloads.tasks.maven import frontier as maven


_STAGES = {
    "c4": ("P0", "P1", "restore"),
    "maven": ("setup", "build", "build-ok", "runtime"),
}


def _status(op):
    return op["status"] if "status" in op else op["feedback"]["exit_code"]


def pause(task, name, ops, candidates):
    """Pause only on new progress. A child sees exactly its own ancestors."""
    if not ops or ops[-1]["kind"] != "TOOL":
        return None
    trunk = name.startswith("trunk")
    if trunk:
        if len(candidates) >= 2:
            return None
    elif not name.startswith("g") or int(name[1]) >= 3:
        return None
    if task not in _STAGES:
        return "attempt" if ops[-1]["role"] == "attempt" else None
    stages = _STAGES[task]
    event = c4.event_for if task == "c4" else maven.event_for
    reason = event(ops[-1])
    if not reason:
        return None
    if trunk:
        if task == "c4":
            return reason if reason == stages[len(candidates)] else None
        previous = candidates[-1]["reason"] if candidates else "setup"
        return reason if stages.index(reason) > stages.index(previous) else None
    # A path that reached a later stage early need not redo it. For Maven
    # build success outranks a failed build at the same generation boundary.
    minimum = (0, 1, len(stages) - 1)[int(name[1])]
    rank = stages.index(reason)
    if rank >= minimum and not any(event(o) in stages[rank:] for o in ops[:-1] if o["kind"] == "TOOL"):
        return reason


def winner(task, paths, endings, ancestor_ops=()):
    """Reconsider pruned paths at audit. Submitted paths cannot be expanded."""
    choices = []
    for path in paths:
        name = path["id"]
        if endings.get(name) == "submitted":
            continue
        tools = [o for o in path["ops"] if o["kind"] == "TOOL"]
        reason = pause(task, name, [*ancestor_ops, *tools], []) if tools else None
        check(reason, "missing progress at PaTR boundary")
        rank = _STAGES.get(task, ("attempt",)).index(reason)
        quality = (rank, _status(tools[-1]) == 0, -int(name.split("p")[1]))
        choices.append((quality, dict(parent=name, reason=reason)))
    if choices:
        return max(choices, key=lambda item: item[0])[1]


def select(candidates, final_segment):
    """A last cut immediately followed by submission has no suffix to explore."""
    return maven.select(candidates, final_segment)
