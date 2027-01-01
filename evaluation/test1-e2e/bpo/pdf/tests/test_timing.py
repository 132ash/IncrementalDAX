import runpy
from pathlib import Path

import pytest


split = runpy.run_path(Path(__file__).resolve().parents[1] / "scripts/timing.py")["split"]


def test_overlap_and_no_wait():
    events = []
    for branch in ["trunk0", "b0p0", "b0p1", "b1p0", "b1p1"]:
        start = 0 if branch == "trunk0" else 10
        events.append(dict(kind="FORK", branch_id=branch, start_ns=start))
        for i, kind in enumerate(("TOOL", "VERIFY")):
            events.append(dict(kind=kind, branch_id=branch, start_ns=start + 4*i,
                               end_ns=start + 4*(i+1), elapsed_ns=4))
    result = dict(events=events, elapsed_ns=21, wait="zero")
    rows = split(result)
    assert [row["phase_s"] for row in rows] == [10e-9] + [11e-9]*4
    events.append(dict(kind="WAIT"))
    with pytest.raises(ValueError, match="WAIT"):
        split(result)
