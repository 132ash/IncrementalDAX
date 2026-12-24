from copy import deepcopy
import json
from pathlib import Path
import subprocess

import pytest

from evaluation.workloads.runner.backends import HOST_BUILD, IDAX, STATIC
from evaluation.workloads.runner.vm.host_source import policy, validate

RUN = Path(__file__).resolve().parents[3] / "evaluation/run.sh"


@pytest.mark.parametrize("mode", ["on", "off"])
def test_dedicated_c_target(tmp_path, mode):
    folder = tmp_path / mode
    subprocess.run([RUN, "init", folder, "--host-source", mode], check=True)
    target = json.loads((folder / "target.json").read_bytes())
    assert policy(target, IDAX) == mode
    assert target["optimization_build"] == HOST_BUILD
    with pytest.raises(ValueError):
        policy(target, STATIC)
    for change in (dict(host_source="auto"), dict(optimization_build="opt19-next"),
                   dict(fair=False), dict(idax_require_kvm_source=False), dict(version_mode="off"),
                   dict(cpu_frequency_settings={"test": 1}), dict(drop_host_caches=True)):
        with pytest.raises(ValueError):
            policy(target | change, IDAX)
    del target["host_source"]
    with pytest.raises(ValueError):
        policy(target, IDAX)
    assert policy(dict(optimization_build="opt19-next"), IDAX) is None


def test_off_rejects_even_a_failed_probe_and_short_progress():
    row = dict(source_hints=False, memslots=1, restoring=False, bound=2,
               stats=dict(private=[0] * 8, binds=2, errors=0, bytes=131072,
                          restore=[131072, 131072], stalled=0, failed=0, standard=3))
    validate("off", False, row)
    for change in (dict(private=[0] * 5 + [1, 0, 0]), dict(bytes=65536), dict(restore=[0, 0]),
                   dict(stalled=1), dict(failed=1), dict(errors=1), dict(binds=1)):
        with pytest.raises(ValueError):
            validate("off", False, row | {"stats": row["stats"] | change})
    with pytest.raises(ValueError):
        validate("off", True, row)
    with pytest.raises(ValueError):
        validate("on", False, row)
    enabled = deepcopy(row)
    enabled["source_hints"] = True
    with pytest.raises(ValueError):
        validate("on", False, enabled)
    enabled["stats"]["private"] = [2, 0, 0, 0, 6, 1, 0, 0]
    validate("on", False, enabled)


def test_frozen_refault_pair():
    from evaluation.checkpoint.files.run import scenario

    files, jobs, waves = scenario("refault", "C")
    assert files == {"tiny": ("make", 4)}
    assert list(jobs) == ["base", "writer", "preadL", "preadR", "mmapL", "mmapR", "shuffleL", "shuffleR"]
    for wave in waves[2:]:
        assert len(wave["paths"]) == 2 and {p["parent"] for p in wave["paths"]} == {"writer"}
    assert set(waves[-1]["release"]) == {"base", "writer"}
