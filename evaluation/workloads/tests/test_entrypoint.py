"""Offline routing and identity checks for the shared application workflow."""
import csv
import json
import os
from pathlib import Path
import subprocess

import pytest

from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.policy import (
    AGENT_CAPS, AGENT_DIR, AGENT_TASKS, BRANCH_CAPS, BRANCH_DIR, BRANCH_GPT_DIR,
    CAPS, EXPLORATION, EXPLORE_CAPS, EXPLORE_TASKS, GRAPHS, graph_path,
)
from evaluation.workloads.inputs import NAMES, OFFLINE, image_tasks, workload
from evaluation.workloads.portable import export

ROOT = GRAPHS.parents[2]
RUN = ROOT / "evaluation/run.sh"
LEGACY_TASKS = {"django", "ruff", "xarray", "hf", "c4", "sqlite"}
COLLECTIONS = [
    (GRAPHS, CAPS, LEGACY_TASKS, "--legacy"),
    (EXPLORATION, EXPLORE_CAPS, EXPLORE_TASKS, ""),
    (AGENT_DIR, AGENT_CAPS, AGENT_TASKS, "--agent"),
    (BRANCH_DIR, BRANCH_CAPS, AGENT_TASKS, "--branch"),
    (BRANCH_GPT_DIR, BRANCH_CAPS, AGENT_TASKS, "--branch-gpt"),
]


def cli(cwd, *args):
    return subprocess.run([RUN, *args], cwd=cwd, capture_output=True, text=True,
                          env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"})


def test_repeat_keeps_the_sealed_cache_but_owns_new_outputs(tmp_path):
    import asyncio
    from evaluation.workloads.runner.host import ready
    source, repeat = tmp_path / "source", tmp_path / "again"
    assert cli(tmp_path, "init", source, "--guest", "1x4096", "--standard-readahead",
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
        asyncio.run(ready(target, "sqlite", "C", build=True))


@pytest.mark.parametrize("directory,caps,tasks,view_flag", COLLECTIONS)
def test_frozen_inputs_match_image_preflight_and_published_digest(directory, caps, tasks, view_flag):
    with (directory / "digests.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == len(caps) == 3 * len(tasks)
    assert set(NAMES) == LEGACY_TASKS | set(EXPLORE_TASKS)
    assert set(OFFLINE) == set(EXPLORE_TASKS) == {"c4", "sqlite", "hf", "tokens", "retail", "maven"}
    assert set(AGENT_TASKS) == set(EXPLORE_TASKS) | {"django", "xarray"}
    prefix = {"--legacy": "", "": "explore-", "--agent": "agent-", "--branch": "branch-",
              "--branch-gpt": "branch-"}[view_flag]
    assert {(r["task"], r["strategy"].removesuffix("-long")) for r in rows} == {
        (task, prefix + strategy) for task in tasks for strategy in ("bpo", "tvcache", "patr")}
    assert {f.name for f in directory.glob("*.json")} == (
        {label + ".json" for label in caps} | {task + ".input.json" for task in tasks})
    assert {row["task"] + "-" + row["strategy"] for row in rows} == set(caps)
    for row in rows:
        label = row["task"] + "-" + row["strategy"]
        source = directory / (label + ".json")
        if directory == BRANCH_GPT_DIR:
            assert graph_path(label) == BRANCH_DIR / source.name
        else:
            assert graph_path(label) == source
        graph = read_graph(source)
        assert graph["digest"] == row["digest"]
        spec = workload(row["task"])["spec"]
        assert image_tasks()[spec["task_id"]]["image"] == spec["image"]


def test_cli_outside_checkout_needs_no_key_for_check_or_init(tmp_path):
    result = cli(tmp_path, "check")
    assert result.returncode == 0, result.stderr
    lines = set(result.stdout.splitlines())
    for directory, caps, _, _ in COLLECTIONS:
        with (directory / "digests.csv").open() as stream:
            for row in csv.DictReader(stream):
                label = f"{row['task']}-{row['strategy']}"
                assert f"{label} {row['digest']} {caps[label]} GiB" in lines
    batch = tmp_path / "a new batch"
    assert cli(tmp_path, "init", batch).returncode == 0
    target = batch / "target.json"
    original = target.read_bytes()
    config = json.loads(original)
    assert config["optimization_build"] == "opt19-next"
    assert Path(config["runtime_root"]) == batch / "runtime"
    assert not config["drop_host_caches"] and config["require_prepared"]
    assert cli(tmp_path, "init", batch).returncode != 0
    assert cli(tmp_path, "sample", batch, "django", "patr", "4").returncode == 2
    assert cli(tmp_path, "sample", batch, "ruff", "patr-long", "4").returncode == 2
    assert cli(tmp_path, "sample", batch, "c4", "agent-bpo", "8").returncode == 2
    assert cli(tmp_path, "record", batch, "django", "patr").returncode == 2
    assert cli(tmp_path, "record", batch, "sqlite", "pilot").returncode == 2
    assert cli(tmp_path, "record", batch, "maven", "bpo").returncode == 2
    assert cli(tmp_path, "record", batch, "ruff", "explore-patr").returncode == 2
    assert cli(tmp_path, "replay", batch, "sqlite-unknown", "C").returncode == 2
    assert cli(tmp_path, "diagnose", batch, "ruff", "fault").returncode == 2
    assert target.read_bytes() == original


@pytest.mark.parametrize("directory,caps,tasks,view_flag", COLLECTIONS)
def test_graph_viewer_is_offline_and_covers_every_fork(tmp_path, directory, caps, tasks, view_flag):
    target = tmp_path / "matrix.html"
    args = ["view", target] + ([view_flag] if view_flag else [])
    result = cli(tmp_path, *args)
    assert result.returncode == 0, result.stderr
    html = target.read_text()
    assert html.count("<svg ") == len(caps) and html.count("<section>") == len(tasks)
    assert html.count(" checked>") == 1
    assert all(f">{name} · " in html for name in caps)
    assert html.count("<path ") == sum(
        bool(p["parent"]) for name in caps
        for wave in read_graph(directory / (name + ".json"))["waves"] for p in wave["paths"])
    assert cli(tmp_path, *args).returncode != 0
    assert target.read_text() == html


def test_agent_catalog_checks_all_tasks_before_publication(tmp_path):
    for path in AGENT_DIR.glob("*.json"):
        (tmp_path / path.name).symlink_to(path)
    digest = tmp_path / "digests.csv"
    missing = tmp_path / "xarray-agent-patr.json"
    missing.unlink()
    assert cli(tmp_path, "catalog", tmp_path, "--agent").returncode != 0
    assert not digest.exists()
    missing.symlink_to(AGENT_DIR / missing.name)
    result = cli(tmp_path, "catalog", tmp_path, "--agent")
    assert result.returncode == 0, result.stderr
    assert digest.read_bytes() == (AGENT_DIR / digest.name).read_bytes()
    assert cli(tmp_path, "catalog", tmp_path, "--agent").returncode != 0


@pytest.mark.parametrize("stage", ["edges", "retained", "layout", "content", "writer", "branch"])
def test_reports_reject_relative_output_outside_checkout(tmp_path, stage):
    args = [tmp_path]
    if stage in ("edges", "retained"):
        args.append(tmp_path)
    args.append("relative-output")
    if stage == "branch":
        args.append("django-patr")
    result = cli(tmp_path, stage + "-report", *args)
    assert result.returncode == 2 and f"evaluation/run.sh {stage}-report " in result.stderr
    assert not list(tmp_path.iterdir())


def test_probe_requires_explicit_host_and_rejects_extra_arguments(tmp_path):
    for args in ([], ["unknown"], ["stock", "patched"]):
        result = cli(tmp_path, "kvm-probe", *args)
        assert result.returncode == 2 and "kvm-probe stock|patched" in result.stderr


def test_expedited_rcu_requires_an_explicit_buffered_guest(tmp_path):
    from evaluation.workloads.runner.backends import IDAX, UPSTREAM
    from evaluation.workloads.runner.vm.host_source import policy

    batch = tmp_path / "rcu"
    for args in ((), ("--standard-handoff",), ("--standard-slim", "buffered"),
                 ("--standard-handoff-placement", "buffered")):
        assert cli(tmp_path, "init", batch, *args, "--guest-expedited").returncode == 2
    assert cli(tmp_path, "init", batch, "--standard-handoff", "buffered", "--guest-expedited").returncode == 0
    target = json.loads((batch / "target.json").read_bytes())
    assert target["guest_expedited"] is True and policy(target, IDAX) == "off"
    with pytest.raises(ValueError):
        policy(target, UPSTREAM)
    for update in (dict(guest_expedited=1), dict(guest_expedited="on"), dict(guest_expedited=False),
                   dict(optimization_build="standard-kvm-handoff-placement")):
        with pytest.raises(ValueError):
            policy(target | update, IDAX)
    del target["ram_lower"]
    with pytest.raises(ValueError):
        policy(target, IDAX)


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


def test_indexed_handoff_cli_only_accepts_c_replay_without_cache_advice(tmp_path):
    run = ["/usr/bin/python3", "-B", "-m", "evaluation.workloads.runner.run",
           str(tmp_path / "target.json"), "c4", str(tmp_path / "out"), "--handoff", "indexed"]
    for flags in (["--replay", "x", "--arm", "S"], ["--record", "bpo"],
                  ["--replay", "x", "--arm", "C", "--reclaim"]):
        result = subprocess.run(run + flags, cwd=ROOT, capture_output=True, text=True)
        assert result.returncode == 2 and "handoff variants require a C replay" in result.stderr
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("option", ["--trace-layout", "--trace-content", "--trace-writers", "--trace-branches"])
def test_layout_trace_rejects_sampling_cache_advice_and_other_arms(tmp_path, option):
    # Exercise the actual parser without reaching a privileged runner.
    run = ["/usr/bin/python3", "-B", "-m", "evaluation.workloads.runner.run",
           str(tmp_path / "target.json"), "ruff", str(tmp_path / "out"), option]
    for flags in (["--replay", "x", "--arm", "M"],
                  ["--replay", "x", "--arm", "C", "--reclaim"],
                  ["--sample", "patr-long", "--arm", "A"],
                  ["--replay", "x", "--arm", "C", "--trace-sources"]):
        result = subprocess.run(run + flags, cwd=ROOT, capture_output=True, text=True)
        assert result.returncode == 2
    assert not (tmp_path / "out").exists()


def test_offline_export_does_not_replace_an_existing_graph(tmp_path):
    source = GRAPHS / "django-patr.json"
    graph = json.loads(source.read_bytes())
    graph["digest"] = "stale"
    invalid = tmp_path / "bad.json"
    invalid.write_text(json.dumps(graph))
    with pytest.raises(ValueError, match="changed graph"):
        read_graph(invalid)
    with pytest.raises(ValueError, match="changed graph"):
        export(invalid, tmp_path / "frozen")
    assert not (tmp_path / "frozen").exists()

    from evaluation.workloads.runner.engine import graph_id
    from evaluation.workloads.runner.events import identity
    feedback = dict(exit_code=0, stdout="a private result")
    op = dict(kind="TOOL", feedback=feedback, expected=identity(feedback), response="private")
    branch = dict(id="root", parent=None, save=None, ops=[op])
    sample = dict(schema=1, capacity=1, task="django", strategy="pilot", input=workload("django"),
                  waves=[dict(paths=[branch], release=[])])
    sample["digest"] = graph_id(sample)
    raw = tmp_path / "sample.json"
    raw.write_text(json.dumps(sample))
    export(raw, tmp_path / "frozen")
    published = tmp_path / "frozen/django-pilot.json"
    original = published.read_bytes()
    assert b"private" not in original and read_graph(published)["digests_only"]
    with pytest.raises(FileExistsError):
        export(raw, tmp_path / "frozen")
    assert published.read_bytes() == original


def test_xarray_replays_the_two_frozen_cuts_and_only_the_original_tools():
    from evaluation.workloads.xarray import expand, first_wave
    from evaluation.workloads.runner.engine import validate, graph_id
    from evaluation.workloads.runner.metrics import quality
    graph = read_graph(GRAPHS / "xarray-bpo.json")
    m = quality(graph)
    assert (m["calls"], m["saves"], m["forks"], m["model_turns"]) == (104, 2, 8, 0)
    assert m["frontier"] == "1 4 4" and m["depth"] == 2
    ops = [op for wave in expand(graph)["waves"] for p in wave["paths"] for op in p["ops"]]
    assert all("timeout --signal=TERM --kill-after=10s 300s bash -o pipefail -c" in op["command"]
               for op in ops if op["kind"] == "TOOL")
    assert sum(op["kind"] == "ARTIFACT" for op in ops) == 7
    assert [op["action"] for op in ops if op["status"] == 127] == ["read_repo/003"]
    assert [op["action"] for op in ops if op["status"] == 141] == ["early_1_inspect/004"]
    prefix = first_wave(graph)
    assert quality(prefix)["calls"] == 17 and validate(prefix) == 1
    graph["waves"][1]["paths"].reverse()
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match="topology"):
        validate(graph)


def test_two_independent_maven_sessions():
    from evaluation.workloads.runner.engine import graph_id
    from evaluation.workloads.runner.metrics import quality, verify_events
    from evaluation.workloads.tasks.maven_smoke import audit
    graph = read_graph(graph_path("maven-offline-smoke"))
    assert graph["digests_only"] and graph["digest"] == "84bb715542fc23629d1f3e291b0edfe4e864c6f101c17e72d1e28f25151bb319"
    stats = quality(graph)
    assert (stats["calls"], stats["forks"], stats["saves"]) == (31, 2, 1)
    events = []
    for wave in graph["waves"]:
        for path in wave["paths"]:
            for i, op in enumerate(path["ops"]):
                observed = op.get("alternate", op)
                events.append(dict(index=i, kind=op["kind"], branch_id=path["id"],
                                   exit_code=observed["status"], feedback_id=observed["expected"]))
    sigpipe, = [e for e in events if e["exit_code"] == 141]
    verify_events(graph, dict(events=events))
    sigpipe["exit_code"] = 0
    with pytest.raises(ValueError, match="off-graph"):
        verify_events(graph, dict(events=events))
    graph["waves"][1]["paths"][0]["ops"][-1]["command"] = "true"
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError, match="verdict"):
        audit(graph)


def test_smoke_keeps_error_text_and_checks_wc():
    from evaluation.workloads.tasks.maven_smoke import feedback
    stamp = "2026-12-28T04:30:22.123456Z"
    error = " main ERROR Log4j API could not find a logging provider.\n"
    size = len(stamp + error)
    output = f"result 0\n{size} smoke.out\n 0 smoke.err\n{size} total\n{stamp}{error}"
    view = dict(stdout=output, stdout_truncated=False, stderr="unchanged")
    normal = feedback(view)
    assert normal["stdout"].endswith("<timestamp>" + error)
    assert "<length> smoke.out" in normal["stdout"] and normal["stderr"] == view["stderr"]
    assert feedback(dict(view, stdout=output.replace(str(size) + " total", "99 total"))) != normal
    assert feedback(dict(view, stdout=stamp + " unrelated\n"))["stdout"].startswith(stamp)
    assert feedback(dict(view, stdout_truncated=True))["stdout"] == output


def test_delivery_checks_both_consumers_of_each_candidate():
    from evaluation.workloads.runner.metrics import quality
    from evaluation.workloads.tasks.c4_delivery import audit
    graph = read_graph(graph_path("c4-delivery"))
    assert graph["digests_only"] and graph["digest"] == "9bf3bf4be15fd3df0abe79a1268215203d44b29ab4423111fa03e6bd89333400"
    stats = quality(graph)
    assert (stats["frontier"], stats["calls"], stats["forks"], stats["saves"]) == ("1 2 4", 20, 6, 3)
    leaf = graph["waves"][-1]["paths"][-1]
    leaf["parent"] = "alpha"
    with pytest.raises(ValueError, match="lineage"):
        audit(graph)
    leaf["parent"] = "beta"
    leaf["ops"][-1]["command"] = "true"
    with pytest.raises(ValueError, match="verification"):
        audit(graph)


def test_delivery_only_masks_the_ls_parent_timestamp_in_the_initial_probe():
    from evaluation.workloads.tasks.c4_delivery import feedback
    graph = read_graph(graph_path("c4-delivery"))
    command = graph["waves"][1]["paths"][1]["ops"][0]["command"]
    listing = "drwxr-xr-x 21 root root   4096 Dec 28 14:14 ..\n800M\tc4_sample\n"
    view = dict(stdout=listing, stdout_truncated=False)
    normal = feedback(view, command)
    assert normal["stdout"] == listing.replace("Dec 28 14:14", "<boot-time>")
    assert feedback(dict(view, stdout=listing.replace("14:14", "15:07")), command) == normal
    assert feedback(dict(view, stdout=listing.replace("800M", "900M")), command) != normal
    assert feedback(view, "ls -la") == view
    assert feedback(dict(view, stdout_truncated=True), command)["stdout"] == listing
