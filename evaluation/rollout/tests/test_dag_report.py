"""Small in-memory replay receipts. The CLI never starts guests or reads model data."""
import csv
import json

import pytest

from evaluation.rollout import dag_report as dag
from evaluation.rollout.events import identity
from evaluation.rollout.matrix import campaign_cases


def matrix(task="hf", strategy="grpo", rounds=1, wait="recorded"):
    events = []
    forks = {"grpo": 0, "bpo": 3, "tvcache": 2}[strategy]
    starts = 4 - forks
    delay = 0 if wait == "zero" else 10**9
    pause = dag.CHECKPOINT_PAUSE_NS if wait == "zero" else 0

    def event(kind, i=0, **kw):
        events.append(dict(kind=kind, group_id="g", branch_id=f"b{i}", event_id=f"e{len(events)}",
                           turn_id=2, status="PASS", start_ns=0, end_ns=10**9, **kw))

    terminals = []
    for i in range(4):
        event("START" if i < starts else "FORK", i)
        event("MODEL_WAIT", i, requested_ns=delay, actual_ns=delay)
        if strategy != "tvcache" or i < starts:
            event("TOOL", i, execution_match=True)
        if forks and not i:
            event("SNAPSHOT", **(dict(checkpoint_pause_requested_ns=pause,
                                      checkpoint_pause_ns=pause + 10**6) if pause else {}))
        event("TERMINAL", i)
        verifier = dict(exit_code=1 - i % 2, timed_out=False)
        if task == "xarray":
            verifier["pytest"] = {"passed": 12} if i % 2 else {"passed": 11, "failed": 1}
        event("VERIFY", i, task_reward=i % 2, verifier=verifier)
        event("RETIRE", i)
        terminals.append(dict(group_id="g", branch_id=f"b{i}", sample=True, terminal_reason="stop",
                              task_reward=i % 2))
    if forks:
        event("RELEASE")
    meta = dict(task_id=dag.TASKS[task], campaign_id=task + strategy, source="live_llm",
                strategy=dag.STRATEGIES[strategy], image={"digest": task}, event_count=len(events),
                events_sha256=identity(task + strategy), resources=dict(memory_mib=8192, vcpu=2))
    if strategy == "bpo":
        meta["branch_turn"] = 2
    if strategy == "tvcache":
        meta["offline_prefix"] = dict(source_campaign_id=task + "grpo", source_events_sha256=identity(task + "grpo"),
                                      source_campaign_sha256=identity(matrix(task)["context"]["campaign"]),
                                      forks=2, snapshots=1, shared_tools=2, executed_tools=2, original_tools=4)
    storage = dict(runtime=dict(device="8:1"), image_cache=dict(device="8:1"))
    targets = {b: dict(build_id=b, require_prepared=True, storage=storage) for b in dag.MAIN_BACKENDS}
    cases = campaign_cases(meta, dag.MAIN_BACKENDS, rounds, targets=targets, host={"name": "local"},
                           verify=True, expected_rollouts=4, wait=wait, checkpoint_pause_ns=pause)
    attempts = []
    for i, case in enumerate(cases):
        c = case["backend"] == dag.C
        run = case["case_id"]
        tools = sum(e["kind"] == "TOOL" for e in events)
        result = dict(case, run_id=run, mode=meta["strategy"], status="PASS", trace_version=2,
                      infra_status="ok", tool_check="execution", replay_equivalent=True,
                      image_cache_reused=True, prepared_cache_verified=True, guest_kernel_release="guest",
                      body_direct_io=c, durable_flush=c, effective=dict(lower_direct_io=c, upper_direct_io=c, damon=not c),
                      expected_rollouts=4, completed_rollouts=4, verified_rollouts=4, successful_rollouts=2,
                      terminal=terminals, planned_tools=tools, returned_tools=tools,
                      events=[dict(e, run_id=run) for e in events],
                      timing=dict(wait_requested_ns=4*delay, wait_actual_ns=4*delay,
                                  checkpoint_pause_ns=pause + 10**6 if pause and forks else 0),
                      lifecycle=[dict(operation=e["kind"].lower()) for e in events
                                 if e["kind"] in ("START", "SNAPSHOT", "FORK")],
                      vm_lifetimes=[{}]*4, snapshot_lifetimes=[{}]*int(bool(forks)),
                      elapsed_ns=(2 if c else 4)*10**9, memory_peak_bytes=(3 if c else 4)*2**30,
                      memory_gib_seconds=8 if c else 12,
                      service_cleanup=dict(verified=True, processes=[], errors=[], ublk=[], source_fds=[], unexpected_vms=[]))
        attempts.append(dict(case=case, status="PASS", attempt=i+1, result=result))
    return dict(context=dict(campaign=meta), cases=cases, attempts=attempts, status="PASS")


def write_grid(root, wait="recorded"):
    for task in dag.TASKS:
        for strategy in dag.STRATEGIES:
            folder = root / f"{task}-{strategy}"
            folder.mkdir()
            (folder / "matrix.json").write_text(json.dumps(matrix(task, strategy, wait=wait)))


def test_csv_runs_use_the_audited_order_and_exclude_checkpoint_pause(tmp_path):
    write_grid(tmp_path, wait="zero")
    path = tmp_path / "runs.csv"
    assert dag.main([str(tmp_path), "--wait", "zero", "--csv", str(path)]) == 0
    with path.open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 18
    assert [r["backend"] for r in rows[:2]] == list(dag.MAIN_BACKENDS)
    assert all(float(r["model_wait_s"]) == 0 and r["passed"] == "2" for r in rows)
    bpo = next(r for r in rows if r["scenario"] == "hf-bpo")
    assert bpo["saved_tools_vs_grpo"] == ""
    assert float(bpo["snapshot_sum_s"]) == pytest.approx(.899)
    assert float(bpo["checkpoint_pauses_s"]) == pytest.approx(.101)
    assert rows[-1]["saved_tools_vs_grpo"] == "2"


def test_report_cli_and_parallel_wait_accounting(tmp_path, capsys):
    write_grid(tmp_path)
    assert dag.main([str(tmp_path)]) == 0
    report = json.loads((tmp_path / "summary.json").read_text())
    assert len(report["cases"]) == 9 and report["verified_per_backend"] == 36
    table = capsys.readouterr().out
    assert "not counterbalanced" in table and "xarray-bpo" in table
    tv = report["cases"]["hf-tvcache"]
    assert tv["design"] == dag.SINGLE
    coverage = tv["coverage"]
    assert (coverage["matched"], coverage["successful"]) == (4, 2)
    assert (coverage["starts"], coverage["forks"], coverage["checkpoints"], coverage["shared_tools"]) == (2, 2, 1, 2)
    assert coverage["recorded_wait_sum_s"] == 4 and tv["metrics"]["model_wait_wall_s"][dag.A] == 1
    assert tv["metrics"]["peak_gib"]["change_percent"] == -25
    assert tv["metrics"]["rollouts_per_hour"][dag.C] == 7200
    assert tv["metrics"]["tool_sum_s"][dag.A] == 2
    assert tv["metrics"]["snapshot_sum_s"][dag.C] == 1
    assert tv["metrics"]["retire_sum_s"][dag.C] == 4
    assert tv["metrics"]["release_sum_s"][dag.C] == 1
    assert tv["metrics"]["outside_model_wait_s"][dag.A] == 3
    assert report["cases"]["xarray-bpo"]["coverage"]["verifiers"]["b0"]["pytest"]["passed"] == 11
    assert report["cases"]["hf-grpo"]["metrics"]["fork_sum_s"]["change_percent"] is None


def test_two_opposite_pairs_use_per_run_mean():
    state = matrix(strategy="bpo", rounds=2)
    state["attempts"][2]["result"]["elapsed_ns"] = 4*10**9
    case = dag.summarize(state, "hf", "bpo")
    assert case["design"] == dag.BALANCED and case["coverage"]["forks"] == 3
    assert case["metrics"]["elapsed_s"][dag.C] == 3
    assert case["metrics"]["rollouts_per_hour"][dag.C] == 4800


def test_zero_wait_cli_keeps_pause_in_wall_only(tmp_path):
    write_grid(tmp_path, wait="zero")
    assert dag.main([str(tmp_path), "--wait", "zero"]) == 0
    report = json.loads((tmp_path / "summary.json").read_text())
    assert report["wait"] == "zero"
    case = report["cases"]["hf-tvcache"]
    assert case["coverage"]["requested_wait_sum_s"] == 0
    assert case["coverage"]["recorded_wait_sum_s"] is None  # The fixture supplies no frozen sources.
    m = case["metrics"]
    assert m["elapsed_s"][dag.A] == m["outside_model_wait_s"][dag.A] == 4
    assert m["model_wait_wall_s"][dag.A] == 0
    assert m["checkpoint_pause_sum_s"][dag.A] == 0.101
    assert m["snapshot_sum_s"][dag.A] == 0.899
    assert report["cases"]["hf-grpo"]["metrics"]["checkpoint_pause_sum_s"][dag.A] == 0
    with pytest.raises(ValueError, match="different wait mode"):
        dag.report(tmp_path, wait="recorded")


def test_zero_wait_validates_each_pause_and_decision():
    state = matrix(strategy="bpo", wait="zero")
    result = state["attempts"][0]["result"]
    wait = next(e for e in result["events"] if e["kind"] == "MODEL_WAIT")
    wait["actual_ns"] = 123
    with pytest.raises(ValueError, match="nonzero model wait"):
        dag.summarize(state, "hf", "bpo", wait="zero")
    wait["actual_ns"] = 0
    snap = next(e for e in result["events"] if e["kind"] == "SNAPSHOT")
    snap["checkpoint_pause_requested_ns"] = 123
    with pytest.raises(ValueError, match="inconsistent checkpoint pause"):
        dag.summarize(state, "hf", "bpo", wait="zero")


def test_equal_zero_wait_schedules_cannot_hide_different_frozen_waits(tmp_path, monkeypatch):
    write_grid(tmp_path, wait="zero")

    def original_waits(state, case, directory, *, oracle):
        per_turn = [3, 2] if oracle else [2, 3]
        case["coverage"].update(recorded_wait_schedule_id=identity(per_turn), recorded_wait_sum_s=sum(per_turn))

    monkeypatch.setattr(dag, "audit_frozen", original_waits)
    with pytest.raises(ValueError, match="GRPO source"):
        dag.report(tmp_path, sampling_root=tmp_path, wait="zero")


def test_no_cache_reuse_and_wrong_bpo_boundary_are_excluded():
    state = matrix(strategy="grpo")
    row = state["attempts"][0]["result"]
    meta = state["context"]["campaign"]
    meta.update(strategy="oracle-tvcache", offline_prefix=dict(
        shared_tools=0, original_tools=4, executed_tools=4, forks=0, snapshots=0))
    with pytest.raises(ValueError, match="prefix reuse"):
        dag.coverage(row, meta)
    state = matrix(strategy="bpo")
    for attempt in state["attempts"]:
        next(e for e in attempt["result"]["events"] if e["kind"] == "SNAPSHOT")["turn_id"] = 3
    with pytest.raises(ValueError, match="turn-two"):
        dag.summarize(state, "hf", "bpo")


def test_nested_tree_requires_measured_checkpoints_and_partitions():
    names = list("abcd")
    prefix = dict(roots=[names], splits=[
        dict(owner="a", turn=2, groups=[["a", "c"], ["b", "d"]]),
        dict(owner="a", turn=4, groups=[["a"], ["c"]]),
        dict(owner="b", turn=3, groups=[["b"], ["d"]])])
    events = [dict(kind="START" if n == "a" else "FORK", branch_id=n) for n in names]
    events += [dict(kind="VERIFY", branch_id=n) for n in names]
    events += [dict(kind="SNAPSHOT", branch_id=s["owner"], turn_id=s["turn"]) for s in prefix["splits"]]
    dag.audit_tree(prefix, events)
    events[-1]["turn_id"] = 2
    with pytest.raises(ValueError, match="checkpoint"):
        dag.audit_tree(prefix, events)
    prefix["splits"][-1]["turn"] = 2
    with pytest.raises(ValueError, match="split"):
        dag.audit_tree(prefix, events)


def test_verifier_counts_and_nonfatal_feedback_differences():
    state = matrix("xarray")
    events = state["attempts"][1]["result"]["events"]
    next(e for e in events if e["kind"] == "TOOL")["strict_match"] = False
    summary = dag.summarize(state, "xarray", "grpo")
    assert summary["feedback_changes"] == [0, 1]
    failed = next(e for e in events if e["kind"] == "VERIFY" and e["task_reward"] == 0)
    failed["verifier"] = dict(failed["verifier"], pytest={"failed": 2, "passed": 10})
    with pytest.raises(ValueError, match="different coverage"):
        dag.summarize(state, "xarray", "grpo")
    passed = next(e for e in events if e["kind"] == "VERIFY" and e["task_reward"] == 1)
    passed["verifier"] = dict(passed["verifier"], pytest={"passed": 11})
    with pytest.raises(ValueError, match="12 passing"):
        dag.summarize(state, "xarray", "grpo")


def test_frozen_audit_checks_original_waits_and_dependencies(monkeypatch, tmp_path):
    meta = dict(strategy="oracle-tvcache")
    events, rows, terminals = [], [], []
    for i in range(4):
        branch = dict(group_id="g", branch_id=f"b{i}")
        terminals.append(branch)
        arrival = dict(branch, kind="ARRIVE", event_id=f"a{i}", turn_id=None)
        wait = dict(branch, kind="MODEL_WAIT", event_id=f"w{i}", turn_id=1)
        events.append(dict(arrival, after=[], payload={"arrival_ns": 0}))
        events.append(dict(wait, after=[f"a{i}"], payload={"observed_wait_ns": 1_000_000_000}))
        rows.append(dict(arrival, status="PASS", start_ns=0, end_ns=1))
        rows.append(dict(wait, status="PASS", start_ns=1, end_ns=1_000_000_001, requested_ns=1_000_000_000,
                         actual_ns=1_000_000_000, wake_error_ns=0))
    monkeypatch.setattr(dag, "load_campaign", lambda path: (meta, events))
    result = dict(terminal=terminals, events=rows, elapsed_ns=2_000_000_000, peak_live=1)
    state = dict(context=dict(campaign=meta), attempts=[dict(result=result)])
    case = dict(wait="recorded", coverage={})
    dag.audit_frozen(state, case, tmp_path, oracle=True)
    assert case["wait_critical_path_s"] == 1 and case["peak_live_vms"] == [1]
    case["wait"] = "zero"
    for row in rows[1::2]:
        row.update(requested_ns=0, actual_ns=0)
    dag.audit_frozen(state, case, tmp_path, oracle=True)
    assert case["wait_critical_path_s"] == 0 and case["recorded_wait_critical_path_s"] == 1
    assert case["coverage"]["recorded_wait_sum_s"] == 4
    assert case["coverage"]["recorded_wait_schedule_id"] == identity(
        [("g", f"b{i}", 1, 10**9) for i in range(4)])
    rows[-1]["requested_ns"] = 10
    with pytest.raises(ValueError, match="different frozen result"):
        dag.audit_frozen(state, case, tmp_path, oracle=True)
    rows[-1]["start_ns"] = 0
    with pytest.raises(ValueError, match="broken dependency"):
        dag.audit_frozen(state, case, tmp_path, oracle=True)
    events[0]["payload"]["arrival_ns"] = 2_000_000_000
    with pytest.raises(ValueError, match="sampling queue"):
        dag.audit_frozen(state, case, tmp_path, oracle=True)


@pytest.mark.parametrize("error", ["missing", "duplicate", "no_memory", "different_score", "missing_event",
                                   "missing_tool", "no_lifecycle", "wrong_wait", "no_cleanup", "truncated"])
def test_reject_incomplete_pair(error):
    state = matrix()
    r = state["attempts"][0]["result"]
    if error == "missing":
        state["attempts"].pop()
    if error == "duplicate":
        state["attempts"].append(state["attempts"][0])
    if error == "no_memory":
        del r["memory_gib_seconds"]
    if error == "different_score":
        next(e for e in r["events"] if e["kind"] == "VERIFY")["task_reward"] = 1
    if error == "missing_event":
        r["events"].pop()
    if error == "missing_tool":
        r["returned_tools"] -= 1
    if error == "no_lifecycle":
        r["lifecycle"].pop()
    if error == "wrong_wait":
        r["timing"]["wait_requested_ns"] -= 1
    if error == "no_cleanup":
        r["service_cleanup"]["verified"] = False
    if error == "truncated":
        r["terminal"][0]["terminal_reason"] = "turn_limit"
    with pytest.raises(ValueError):
        dag.summarize(state, "hf", "grpo")


def test_reject_missing_case_and_unrelated_tvcache_source(tmp_path):
    write_grid(tmp_path)
    last = tmp_path / "c4-tvcache/matrix.json"
    state = json.loads(last.read_text())
    last.unlink()
    with pytest.raises(SystemExit):
        dag.main([str(tmp_path)])
    assert not (tmp_path / "summary.json").exists()
    meta = state["context"]["campaign"]
    meta["offline_prefix"]["source_events_sha256"] = "another campaign"
    for case, attempt in zip(state["cases"], state["attempts"]):
        case["campaign_identity"] = identity(meta)
        del case["case_id"]
        case["case_id"] = identity(case)[:20]
        attempt["case"] = case
        attempt["result"].update(case)
    last.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="GRPO source"):
        dag.report(tmp_path)
