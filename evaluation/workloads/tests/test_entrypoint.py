"""Offline routing and identity checks for the shared application workflow."""
import json

import pytest

from evaluation.workloads.runner.run import parse_args
from evaluation.workloads.runner.policy import BPO_TASKS
from evaluation.workloads.inputs import NAMES, OFFLINE
from evaluation.workloads.tests.cli import cli


def test_current_catalog_and_offline_commands(tmp_path):
    assert set(NAMES) == set(BPO_TASKS) == {"c4", "maven", "pdf", "cython", "xarrayclean", "fasttext"}
    assert set(OFFLINE) == set(NAMES) - {"xarrayclean"}
    assert cli(tmp_path, "check").returncode == 0
    for command in ("record", "catalog", "diagnose", "view", "validate", "suite"):
        assert cli(tmp_path, command, tmp_path / "batch").returncode == 2
    assert not (tmp_path / "batch").exists()


def test_repeat_keeps_the_sealed_cache_but_owns_new_outputs(tmp_path):
    import asyncio
    from evaluation.workloads.runner.host import ready
    source, repeat = tmp_path / "source", tmp_path / "again"
    assert cli(tmp_path, "init", source, "--guest", "1x4096", "--standard-batched-report",
               "buffered", "--guest-expedited").returncode == 0
    assert cli(tmp_path, "repeat", source, repeat).returncode != 0
    cache = source / "prepared-caches" / "idax-full"
    cache.mkdir(parents=True)
    (cache / "fixture.json").write_text("{}")
    assert cli(tmp_path, "repeat", source, repeat).returncode == 0
    before = json.loads((source / "target.json").read_text())
    target = repeat / "target.json"
    assert json.loads(target.read_text()) == dict(before, repeat_of=str(source),
                                                  runtime_root=str(repeat / "runtime"))
    assert cli(tmp_path, "repeat", source, repeat).returncode != 0
    assert cli(tmp_path, "repeat", source, cache / "nested").returncode != 0
    with pytest.raises(ValueError, match="replay-only"):
        asyncio.run(ready(target, "c4", "C", build=True))


def test_probe_requires_explicit_host_and_rejects_extra_arguments(tmp_path):
    for args in ([], ["unknown"], ["stock", "patched"]):
        result = cli(tmp_path, "kvm-probe", *args)
        assert result.returncode == 2 and "kvm-probe stock|patched" in result.stderr


def test_expedited_rcu_requires_unambiguous_guest_readback():
    from evaluation.workloads.runner.vm.damon import boot_args, check_rcu

    base = boot_args(8192)
    arg = " rcupdate.rcu_expedited=1"
    assert "rcupdate." not in base and boot_args(8192, expedited=True) == base + arg
    control = dict(cmdline=base, rcu_expedited=0, rcu_normal=0, rcu_normal_after_boot=0)
    enabled = dict(control, cmdline=base + arg, rcu_expedited=1)
    check_rcu(control, False)
    check_rcu(enabled, True)
    for update in (dict(cmdline=base), dict(cmdline=base + arg * 2), dict(rcu_expedited=0),
                   dict(rcu_normal=1), dict(rcu_normal_after_boot=1), dict(rcu_expedited=None)):
        with pytest.raises(ValueError):
            check_rcu(enabled | update, True)


def test_only_the_correct_replay_arm_accepts_each_switch(tmp_path, capsys):
    paths = [str(tmp_path / "target.json"), "c4", str(tmp_path / "out")]
    for switch, arm, other, reason in [
        (["--handoff", "indexed"], "C", "S", "handoff variants require a C replay"),
        (["--clear-cache"], "S", "C", "clear-cache requires an S replay"),
    ]:
        replay = ["--replay", "x", "--arm"]
        assert parse_args(paths + switch + replay + [arm]).arm == arm
        for flags in (replay + [other], ["--sample", "rollout-bpo"], replay + [arm, "--reclaim"]):
            with pytest.raises(SystemExit) as error:
                parse_args(paths + switch + flags)
            assert error.value.code == 2 and reason in capsys.readouterr().err
