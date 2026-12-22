"""Never promote a lower median by losing a slow window or moving cost to close."""
from importlib import import_module

import pytest

recompute = import_module("improvements.standard-kvm.results.next.recompute")


def test_round_order_and_total_time_guard():
    jobs = list(recompute.recheck.jobs())
    assert len(jobs) == 18
    rows = []
    for task in ("pread", "mmap", "shuffle"):
        assert "".join(g for g, j in jobs if j[2] == task) == "ONNOON"
        for arm in "KON":
            for n in range(1, 4):
                elapsed = {"K": 10000, "O": 11000, "N": (9000, 12000, 9000)[n-1]}[arm]
                rows.append(dict(task=task, group=arm, round=n, elapsed_ns=elapsed,
                                 total_ns=max(elapsed, 12601 if arm == "N" else 12000)))
    comparison = list(recompute.comparisons(rows))
    assert len(comparison) == 6
    assert all(r["K_ok"] and r["O_ok"] and r["N_max"] == 12000 and r["N_O_2"] > 1
               for r in comparison[::2])
    assert all(not r["K_ok"] and not r["O_ok"] for r in comparison[1::2])
    with pytest.raises(ValueError, match="missing round"):
        list(recompute.comparisons(rows[:-1]))
