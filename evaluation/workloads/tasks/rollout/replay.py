"""Strip only complete Maven clock fields after exact offline compilation."""
from ..maven_smoke import feedback as provider_clock
import re

_DURATION = re.compile(
    r"(?m)^(\[INFO\] [^\n]+ \.{2,} (?:FAILURE|SUCCESS) \[) *[0-9]+\.[0-9]{3} s\]$"
)
_TOTAL = re.compile(r"(?m)^(\[INFO\] Total time: ) +[0-9]+\.[0-9]{3} s$")
_FINISHED = re.compile(r"(?m)^(\[INFO\] Finished at: )\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def replay_feedback(task, view):
    if task != "maven":
        return view
    view = provider_clock(view)
    out = view.copy()
    for stream in ("stdout", "stderr"):
        value = view[stream]
        if not view[stream + "_truncated"]:
            value = _DURATION.sub(r"\1<duration>]", value)
            value = _TOTAL.sub(r"\1<duration>", value)
            value = _FINISHED.sub(r"\1<timestamp>", value)
        out[stream] = value
    return out
