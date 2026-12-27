"""Exercise recording, publication and tamper checks without privileged guests."""
import asyncio
import hashlib
import json

import pytest

from evaluation.workloads.inputs import workload
from evaluation.workloads.portable import portable
from evaluation.workloads.record import collect
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.events import identity
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import EXPLORE_STRATEGIES


class Recorder:
    """Use a tied first score and a higher second score on subsequent frontiers."""
    def __init__(self, strategy):
        self.graph = dict(schema=1, task="c4", strategy=strategy, origin="controlled",
                          input=workload("c4"), waves=[])
        self.rows = []

    async def wave(self, jobs):
        self.current = dict(paths=[], release=[])
        paths = []
        for name, parent, job in jobs:
            path = Candidate(self, name, parent)
            paths.append(path)
            self.current["paths"].append(path.path)
            await job(path)
        return paths

    async def close_wave(self, paths, saves=(), release=()):
        for p in paths:
            if p.name in saves:
                p.path["save"] = p.name
        self.current["release"] = list(release)
        self.graph["waves"].append(self.current)


class Candidate:
    def __init__(self, engine, name, parent):
        self.engine, self.name = engine, name
        self.path = dict(id=name, parent=parent, save=None, ops=[])

    async def exec(self, command, kind):
        state = json.dumps([self.engine.graph["input"]["cwd"], False, False, True])
        rank = 2 if self.name.endswith("p1") and self.name != "s0p1" else 1
        result = dict(stdout=f"{rank}\n" if kind == "SCORE" else "", stderr="", exit_code=0,
                      timed_out=False, signal=None, stdout_truncated=False, stderr_truncated=False,
                      shell_state_id=hashlib.sha256(state.encode()).hexdigest())
        self.path["ops"].append(dict(kind=kind, command=command, stdin="", timeout=900,
                                     feedback=result, expected=identity(result)))
        self.engine.rows.append(dict(elapsed_ns=100))
        return result


@pytest.mark.parametrize("strategy", EXPLORE_STRATEGIES)
def test_explore_capture_and_rehash(strategy):
    engine = Recorder(strategy)
    asyncio.run(collect(engine))
    engine.graph["digest"] = graph_id(engine.graph)
    graph = portable(engine.graph)
    q = quality(graph)
    assert (q["forks"], q["calls"], q["model_turns"], q["wait_sum_s"]) == (11, 12, 0, 0)
    waves = graph["waves"]
    if strategy == "explore-bpo":
        assert (q["depth"], q["saves"], q["frontier"]) == (4, 4, "1 1 1 1 8")
        waves[-1]["paths"][0]["parent"] = "cut3"
    elif strategy == "explore-tvcache":
        assert (q["cache_hits"], q["across_batches"], q["evicted"]) == (20, 13, 1)
        assert waves[4]["release"] == ["cut0"]
        waves[-1]["paths"][0]["cached_turns"].pop(0)
    else:
        assert (q["depth"], q["saves"], q["pruned"], q["scores"]) == (7, 7, 3, 8)
        assert [w["selected"] for w in waves[1::2]] == ["s0p0", "s1p1", "s2p1", "s3p1"]
        waves[3]["paths"][0]["rank"] = 0
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError):
        validate(graph)


def test_explore_publication_binds_all_inputs_and_decisions(tmp_path):
    from evaluation.workloads.runner.policy import EXPLORATION, EXPLORE_CAPS, EXPLORE_TASKS
    from evaluation.workloads.runner.run import catalog, check_inputs

    assert set(EXPLORE_CAPS.values()) == {12}
    for name in EXPLORE_CAPS:
        (tmp_path / f"{name}.json").symlink_to(EXPLORATION / f"{name}.json")
    with pytest.raises(FileNotFoundError):
        catalog(tmp_path)
    assert not (tmp_path / "digests.csv").exists()
    for task in EXPLORE_TASKS:
        (tmp_path / f"{task}.input.json").symlink_to(EXPLORATION / f"{task}.input.json")
    catalog(tmp_path)
    assert (tmp_path / "digests.csv").read_bytes() == (EXPLORATION / "digests.csv").read_bytes()
    with pytest.raises(FileExistsError):
        catalog(tmp_path)
    inventory = check_inputs(tmp_path, EXPLORE_CAPS)
    for task in EXPLORE_TASKS:
        commands = []
        for strategy in EXPLORE_STRATEGIES:
            graph = inventory[f"{task}-{strategy}"]
            paths = [p for w in graph["waves"] for p in w["paths"]]
            commands.append({p["id"]: p["ops"][0]["command"] for p in paths})
            assert all("feedback" not in o and o["status"] == 0 for p in paths for o in p["ops"])
            assert sum(o["kind"] == "VERIFY" for p in paths for o in p["ops"]) == (
                5 if strategy == "explore-patr" else 8)
        assert commands[0] == commands[1] == commands[2]
