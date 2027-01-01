"""No model, disk preparation or VM required."""
import asyncio
import json
import pytest

from evaluation.test2.scripts.batch import dispatch
from evaluation.test2.scripts.report import next_level, normalized_p95, vm_samples


@pytest.mark.parametrize("failed, order", [
    (1, [1]), (2, [1, 2]), (3, [1, 2, 4, 3]), (6, [1, 2, 4, 6, 5]),
    (9, [1, 2, 4, 6, 8, 10, 9]), (11, [1, 2, 4, 6, 8, 10]),
])
def test_stop_and_refine(failed, order):
    rows = []
    while n := next_level(rows):
        assert n == order[len(rows)]
        rows.append(dict(n=n, passed=n < failed))
    assert len(rows) == len(order)


def test_paired_tail():
    base = [200, 160, 230, 130] * 4
    assert normalized_p95(base, base) == 1
    assert normalized_p95(base[:-1] + [260], base) == 2
    assert normalized_p95(base[:-1] + [261], base) > 2
    with pytest.raises(ValueError):
        normalized_p95(base[:-1], base)


def test_closed_loop():
    seen = []
    async def job(i, key):
        seen.append(i)
        if i == 0:
            while 3 not in seen:
                await asyncio.sleep(0)
        if i == 1:
            await asyncio.sleep(0)
        seen.append(-i-1)
    asyncio.run(asyncio.wait_for(dispatch("abcd", 2, job, stagger=0), timeout=1))
    assert seen == [0, 1, -2, 2, -3, 3, -4, -1]


def test_dispatch_stops_on_error():
    seen = []
    async def job(i, key):
        seen.append(i)
        raise ValueError("first divergence")
    with pytest.raises(ExceptionGroup):
        asyncio.run(dispatch("abcd", 1, job, stagger=0))
    assert seen == [0]


def test_steady_window(tmp_path):
    path = tmp_path / "series.jsonl"
    def sample(t, vms):
        procs = {str(i): dict(category="vmm", in_cgroup=True) for i in range(vms)}
        procs["server"] = dict(category="broker", in_cgroup=True)
        return json.dumps(dict(monotonic_ns=t, cpu=dict(processes=procs), pressure_us=dict(cpu=dict(some=t))))
    path.write_text("\n".join(sample(*pair) for pair in [(0, 1), (10, 3), (30, 2), (40, 6)]))
    assert vm_samples(path, 5, 35) == dict(vm_mean=2.5, vm_peak=3, vm_peak_all=6, cpu_some_us=40)
    with pytest.raises(ValueError):
        vm_samples(path, 0, 50)
