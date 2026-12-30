"""A single physical edge can include both independent and prompted copies."""
from copy import deepcopy

import pytest

from evaluation.workloads.runner.events import identity
from evaluation.workloads.common.graphs.trie import fold
from evaluation.workloads.common.graphs.sampling import counts, path_rows, prefix_rows, tables, verify_errors
from evaluation.workloads.tests.fixtures import Engine, Provider, clean_service, sample


def operation(kind, command):
    status = int(command == "ls")
    feedback = dict(exit_code=status, stdout="ABSENT" if kind == "ARTIFACT" else "")
    return dict(kind=kind, command=command, timeout=900, stdin="", status=status,
                feedback=feedback, expected=identity(feedback))


def fixture():
    seqs, paths = {}, []
    suggestion = identity(dict(command="ls", role="inspect", origins=["t0", "t1"]))
    for i in range(8):
        name = f"t{i}"
        calls = ["ls" if i < 7 else "ls -A", "pwd" if i < 4 else "echo"]
        inf = dict(prompt_tokens=10, completion_tokens=2)
        seqs[name] = [dict(role="inspect", hint=suggestion if i >= 2 else None, adopt=2 <= i < 6, inference=inf),
                      dict(role="attempt", hint=None, adopt=False, inference=inf)]
        ops = [operation("TOOL", cmd) for cmd in calls]
        ops.extend([operation("ARTIFACT", "hash"), operation("VERIFY", "test")])
        paths.append(dict(id=name, parent=None, save=None, ops=ops))
    source = dict(strategy="rollout-tvcache", waves=[dict(paths=paths[:2]), dict(paths=paths[2:])],
                  limits=dict(stages=[2] * 7), turns=seqs, endings=dict.fromkeys(seqs, "budget"),
                  scores=dict.fromkeys(seqs, dict(passed=False, score=0, checks={"script": False})))
    return source, dict(waves=fold(paths), digest="b"*64)


def test_maven_failure_output_survives_a_successful_log_display():
    from evaluation.workloads.common.graphs.sampling import maven_observations
    def tool(status, stdout="", stderr=""):
        return dict(feedback=dict(exit_code=status, stdout=stdout, stderr=stderr))
    actions = [tool(127), tool(0, "[INFO] BUILD FAILURE\n[INFO] Total time:  16.704 s\n"),
               tool(0, stderr="[INFO] BUILD SUCCESS\n[INFO] Finished at: 2026-12-29T12:41:15Z\n"),
               tool(0, "drwxr-xr-x  7 root root 4096 Dec 29 12:41 .hidden\n"),
               tool(0, "grep 'BUILD FAILURE' log\n"),
               tool(0, stderr="2026-12-29T12:41:15.012345678Z main DEBUG configuration\n")]
    assert maven_observations(actions) == dict(nonzero_tools=[1], maven_failure_output=[2],
                                              maven_success_output=[3], maven_clock_output=[2, 3],
                                              dated_listing_output=[4], log_clock_output=[6])


def test_merged_copies_are_counted_at_their_own_position():
    g, frozen = fixture()
    nodes = prefix_rows("x", g, frozen)
    paths = list(path_rows("x", g))
    q = counts(g, paths, nodes)
    assert q["merged_visible"] == 5 and q["merged_unhinted"] == 6
    assert q["merged_fixed"] == 10 and q["replay_fixed"] == 6
    assert q["failed_tools"] == 7 and q["passed"] == 0
    assert q["roots"] == 2 and q["saves"] == 1 and q["forks"] == 2
    assert q["hints"] == 6 and q["adopted"] == 4 and q["retyped"] == q["changed"] == 1
    assert all(p["roles"] == "inspect attempt" and p["submit_output_tokens"] is None for p in paths)
    assert nodes[0]["successors"] == 2 and nodes[0]["tool_depth"] == 1
    assert nodes[-1]["tool_depth"] == 2
    nodes[0]["merged_visible"] = 0
    with pytest.raises(ValueError, match="totals"):
        counts(g, paths, nodes)


def test_expansion_must_recover_actions_even_if_the_modified_trie_is_canonical():
    g, frozen = fixture()
    changed = deepcopy(g)
    changed["waves"][0]["paths"][1]["ops"][0]["status"] = 0
    with pytest.raises(ValueError, match="logical actions"):
        prefix_rows("x", changed, frozen)


def test_assigned_prefix_does_not_justify_a_merge_or_switch_pilots():
    from evaluation.workloads.common.sampling import flash
    from evaluation.workloads.common.sampling.rollout import action_key, hint, suggestions

    g, _ = fixture()
    g.update(schedule=flash.MAVEN_SCHEDULE, limits={})
    logical = [p for w in g["waves"] for p in w["paths"]]
    for i, path in enumerate(logical):
        # t4 ignores t0's suggestion and follows t1 independently.
        cmd = "pwd" if i in (0, 2, 3) else "ls -A"
        first = dict(operation("TOOL", cmd), role="inspect")
        if i == 3:  # Same command, different observed state.
            first["feedback"]["stdout"] = "other"
            first["expected"] = identity(first["feedback"])
        path["ops"][:2] = [first, dict(operation("TOOL", "mvn -o compile"), role="attempt")]
    catalog = suggestions(logical[:2], g["turns"], schedule=g["schedule"])
    g["assignments"] = catalog["assignments"]
    for path in logical:
        name, prefix = path["id"], []
        for turn, op in zip(g["turns"][name], path["ops"]):
            offer = hint(catalog, prefix, name=name)
            turn.update(hint=identity(offer) if offer else None, adopt=bool(offer and name != "t4"))
            prefix.append(action_key(op))
    paths = list(path_rows("x", g))
    stats = counts(g, paths, prefix_rows("x", g, dict(waves=fold(logical), digest="b"*64)))
    assert stats["assigned_paths"] == 6 and stats["assigned_tools"] == 10
    assert stats["hints"] == 8 and stats["adopted"] == 7 and stats["changed"] == 1
    assert paths[3]["adopted"] == 1 and paths[3]["assigned_tools"] == 2
    assert paths[4]["assigned_origin"] == paths[4]["hint_origins"] == "t0"
    assert stats["merged_visible"] == 7 and stats["merged_unhinted"] == 3
    assert stats["sample_tools"] == 16 and stats["replay_tools"] == 6
    g["turns"]["t4"][1]["hint"] = g["turns"]["t7"][1]["hint"]
    with pytest.raises(ValueError, match="visible prefix"):
        list(path_rows("x", g))


def test_missing_receipts_prevent_output(tmp_path):
    (tmp_path / "upstream/sample").mkdir(parents=True)
    (tmp_path / "frozen").mkdir()
    (tmp_path / "frozen/maven-rollout-bpo.json").write_text("{}")
    with pytest.raises(ValueError, match="missing"):
        tables(tmp_path)


def test_failed_child_needs_an_unreleased_checkpoint_and_a_retired_parent():
    from evaluation.workloads.common.graphs.sampling import _check_failed_owners
    parent = dict(id="trunk0", parent=None, save="trunk0")
    child = dict(id="b0p0", parent="trunk0", save=None)
    paths = {p["id"]: p for p in (parent, child)}
    from evaluation.workloads.common.sampling import flash
    graph = dict(task="maven", schedule=flash.SHARED_SCHEDULE, waves=[dict(paths=[parent])],
                 limits=dict(resolver_options="attempts:0", process_limit=8192, shell_env={}))
    events = [
        dict(branch_id="trunk0", kind="START", end_ns=1, resolver_options="attempts:0",
             shell_env_id=identity({}), shell_limit=8192),
        dict(branch_id="trunk0", kind="SNAPSHOT", end_ns=2, checkpoint_id="trunk0", snapshot_id="checkpoint"),
        dict(branch_id="trunk0", kind="RETIRE", end_ns=3),
        dict(branch_id="b0p0", kind="FORK", start_ns=4, end_ns=5, parent_branch_id="trunk0",
             checkpoint_id="trunk0", snapshot_id="checkpoint"),
    ]
    _check_failed_owners(graph, paths, events)
    release = dict(branch_id="trunk0", kind="RELEASE", snapshot_id="checkpoint")
    for altered in (events[:-1] + [dict(events[-1], start_ns=2)],
                    events[:-1] + [dict(events[-1], snapshot_id="wrong")],
                    events[:-1] + [release, events[-1]]):
        with pytest.raises(ValueError, match="failed VM parent"):
            _check_failed_owners(graph, paths, altered)


def test_provider_stop_requires_all_retries_of_same_prompt_in_current_attempt():
    error = dict(request_id="t4-1", prompt_sha256=identity("prompt"), reservations=[])
    graph = dict(turns={"t4": []}, errors={"t4": error}, endings={"t4": "provider_error"})
    entries = [dict(event="catalog"), dict(event="reserve", request_id="t4-1"), dict(event="catalog")]
    for _ in range(5):
        i = len(entries)
        error["reservations"].append(i)
        entries.append(dict(event="reserve", index=i, request_id="t4-1", prompt_sha256=identity("prompt")))
        entries.append(dict(event="unknown", reservation=i, status=200))
    verify_errors(graph, entries)
    with pytest.raises(ValueError, match="five failed"):
        verify_errors(graph, entries[:-2])
    entries[-1]["status"] = 401
    with pytest.raises(ValueError, match="five failed"):
        verify_errors(graph, entries)
    entries[-1]["status"] = 200
    entries[2]["decision_format"] = "shell-v1"
    for status in (None, 429, 500, 502, 504):
        entries[-1]["status"] = status
        verify_errors(graph, entries)
    entries[-2]["prompt_sha256"] = identity("another attempt")
    with pytest.raises(ValueError, match="five failed"):
        verify_errors(graph, entries)


def test_excess_output_can_only_be_reported_as_rejected(tmp_path):
    import json
    from evaluation.workloads.common.sampling import agent_provider as api
    from evaluation.workloads.inputs import workload
    from evaluation.workloads.common.sampling.provenance import charge, rollout

    name = "maven-rollout-bpo"
    upstream = tmp_path / "upstream"
    (tmp_path / "frozen").mkdir()
    (upstream / "sample").mkdir(parents=True)
    failure = upstream / "failed" / (name + "-1")
    failure.mkdir(parents=True)
    result = dict(status="FAIL", variant="A", backend="agentenv-upstream", build_id=rollout.BUILDS["A"],
                  service_cleanup=clean_service(), failure_phase="rollout", error="AgentProviderError")
    (failure / "result.json").write_text(json.dumps(result))
    (failure / "request.json").write_text(json.dumps(dict(workload=workload("maven"))))
    (failure / "feedback.jsonl").write_text("")
    model = api.DEFAULT_MODEL
    params = dict(request_id="trunk0-1", prompt_sha256=identity("prompt"), model=model, api="responses")
    out, inp, upper = api.MAX_OUTPUT + 1, 50, 1500
    p, c, _, w = api.RATES[model]
    reserve = (max(p, w) * upper + api.MAX_OUTPUT * c) / 1e6
    cost = api._price(model, inp, out)
    rows = [
        dict(event="initial", graph=name, tokens=0, usd=0),
        dict(event="catalog", graph=name, tokens=0, usd=0, index=1,
             models=[model], price_id=identity(api.PRICING)),
        dict(event="reserve", graph=name, tokens=upper+api.MAX_OUTPUT, usd=reserve, index=2, timeout_s=60, **params),
        dict(event="receipt", graph=name, tokens=inp+out-upper-api.MAX_OUTPUT, usd=cost-reserve,
             index=3, reservation=2, cache_hit_tokens=0, cache_write_tokens=0, prompt_tokens=inp,
             completion_tokens=out, cost_usd=cost, provider_request_sha256=identity("request"),
             response_sha256=identity("output"), observed_wait_ns=1000, **params),
    ]
    (upstream / "costs").mkdir()
    (upstream / "costs" / (name + ".jsonl")).write_text("".join(json.dumps(r) + "\n" for r in rows))
    with pytest.raises(ValueError, match="unverified usage"):
        charge(rows[-1])
    with pytest.raises(ValueError, match="completion token limit"):
        tables(tmp_path)
    data = tables(tmp_path, quarantine_overflow=True)
    assert not data["sampling"] and not data["paths"] and not data["prefixes"]
    assert data["overflow"][0]["usage_usd"] == pytest.approx(cost)
    assert data["rejected"][0]["reserved_usd"] == pytest.approx(reserve)
    assert data["failures"][0]["over_limit"] == 1

    # A fresh attempt may use a different predeclared budget. It cannot
    # retroactively change the ceiling of the failed attempt or erase its cost.
    from evaluation.workloads.common.sampling.billing import graph_costs, reconcile
    cfg = dict(decision_format="shell-v1", max_completion_tokens=api.SHELL_OUTPUT)
    reserve2 = (max(p, w) * upper + api.SHELL_OUTPUT * c) / 1e6
    rows.extend([dict(rows[1], index=4, **cfg),
                 dict(rows[2], index=5, tokens=upper + api.SHELL_OUTPUT, usd=reserve2),
                 dict(rows[3], index=6, reservation=5, tokens=inp + out - upper - api.SHELL_OUTPUT,
                      usd=cost - reserve2, provider_request_sha256=identity("another request"))])
    groups, over = reconcile(name, rows, set(), quarantine_overflow=True)
    assert len(over) == 1 and over[0]["attempt"] == 1
    inference = {k: rows[-1][k] for k in api.META_KEYS}
    graph = dict(turns=dict(trunk0=[dict(inference=inference)]), tokens=2*(inp+out), estimated_usd=2*cost,
                 provider=dict(api.branch_config(model), http_concurrency=4, **cfg))
    summary = graph_costs(graph, rows, groups)
    assert summary["over_limit"] == 0 and summary["catalogs"] == 2
    assert summary["decisions"] == 1 and summary["usage_usd"] == pytest.approx(2*cost)
    rows[4]["max_completion_tokens"] += 1
    with pytest.raises(ValueError, match="output ceiling"):
        reconcile(name, rows, set(), quarantine_overflow=True)


def test_register_and_block_missing_or_changed_batch(tmp_path):
    import csv
    import json
    from evaluation.workloads.common.graphs.sampling import approved, register, prepare_freeze, write_audit

    register(tmp_path, flash=False)
    register(tmp_path, flash=False)
    inventory = tmp_path / "registration.json"
    rows = json.loads(inventory.read_bytes())
    assert len({r["graph"] for r in rows}) == 24 and rows[0]["task"] == "maven"
    assert all(r["http_concurrency"] == 4 and r["limits"]["max_usd"] == 4 for r in rows)
    raw = tmp_path / "upstream/sample" / rows[0]["graph"]
    raw.mkdir(parents=True)
    ledger = tmp_path / "upstream/costs" / (rows[1]["graph"] + ".jsonl")
    ledger.parent.mkdir()
    ledger.write_text('{"broken":')
    with pytest.raises(ValueError, match="upstream batch"):
        prepare_freeze(tmp_path)
    assert not (tmp_path / "frozen").exists()
    with pytest.raises(ValueError, match="0/24"):
        write_audit(tmp_path, tmp_path / "audit")
    with (tmp_path / "audit/manifest.csv").open() as f:
        manifest = list(csv.DictReader(f))
    assert len(manifest) == 24 and manifest[0]["status"] == "missing_ledger"
    assert manifest[1]["status"] == "invalid_ledger"
    assert all(r["status"] == "missing" and not r["digest"] for r in manifest[2:])
    with pytest.raises(ValueError, match="incomplete"):
        approved(tmp_path)
    rows[0]["limits"]["max_usd"] = 5
    inventory.write_text(json.dumps(rows))
    with pytest.raises(ValueError, match="registration changed"):
        register(tmp_path, flash=False)
    inventory.unlink()
    with pytest.raises(ValueError, match="after sampling"):
        register(tmp_path, flash=False)


def serial_ledger():
    from evaluation.workloads.common.sampling import agent_provider as api
    from evaluation.workloads.common.sampling.billing import SHELL

    label = "maven-rollout-bpo"
    model = api.DEFAULT_MODEL
    args = dict(request_id="trunk0-1", prompt_sha256=identity("prompt"), model=model, api="responses")
    limit = api.SHELL_OUTPUT
    p, c, _, w = api.RATES[model]
    cost = api._price(model, 100, 2)
    held = (max(p, w) * 900 + c * limit) / 1e6
    rows = [dict(event="initial", graph=label, tokens=0, usd=0)]
    def add(event, usd=0, tokens=0, **kw):
        rows.append(dict(event=event, graph=label, index=len(rows), tokens=tokens, usd=usd, **kw))
    add("catalog", models=[model], price_id=identity(api.PRICING), **SHELL, http_concurrency=4)
    add("reserve", held, limit+900, timeout_s=60, attempt=1, queued_ns=2, inflight=1, started_ns=50, **args)
    add("unknown", status=429, error="rate_limit", reservation=2, http_peak=1, finished_ns=60, retry_after_ns=30)
    add("reserve", held, limit+900, timeout_s=60, attempt=2, queued_ns=32, inflight=1, started_ns=92, **args)
    add("receipt", cost-held, 102-limit-900, reservation=4, cache_hit_tokens=0, cache_write_tokens=0,
        prompt_tokens=100, completion_tokens=2, cost_usd=cost, provider_request_sha256=identity("request"),
        response_sha256=identity("output"), observed_wait_ns=1000, http_peak=1, finished_ns=95, **args)
    return label, rows


def test_unfrozen_sample_audits_raw_evidence_without_export(tmp_path, monkeypatch):
    import json
    from evaluation.workloads.runner.engine import graph_id
    from evaluation.workloads.common.sampling import provenance
    from evaluation.workloads.common.graphs import sampling

    sampling.register(tmp_path, flash=False)
    label, template = serial_ledger()
    folder = tmp_path / "upstream/sample" / label
    folder.mkdir(parents=True)
    ledger = tmp_path / "upstream/costs" / (label + ".jsonl")
    ledger.parent.mkdir()
    graph = sample("bpo", early=True)
    path, = sampling.segments(graph)
    artifact, = (op for op in path["ops"] if op["kind"] == "ARTIFACT")
    artifact["feedback"]["stdout"] = "ABSENT\n"
    artifact["expected"] = identity(artifact["feedback"])
    rows = template[:2]
    for turn in graph["turns"][path["id"]]:
        meta = turn["inference"]
        i = len(rows)
        debit = dict(template[2], request_id=meta["request_id"], prompt_sha256=meta["prompt_sha256"],
                     index=i, started_ns=i)
        rows.append(debit)
        rows.append(dict(template[-1], **meta, index=i+1, reservation=i, finished_ns=i+1,
                         tokens=meta["prompt_tokens"] + meta["completion_tokens"] - debit["tokens"],
                         usd=meta["cost_usd"] - debit["usd"]))
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    graph.update(tokens=sum(r["tokens"] for r in rows), estimated_usd=sum(r["usd"] for r in rows))
    graph["digest"] = graph_id(graph)
    (folder / "graph.json").write_text(json.dumps(graph))
    (folder / "request.json").write_text(json.dumps(dict(workload=graph["input"])))
    result = dict(status="PASS", variant="A", backend="agentenv-upstream", build_id=provenance.rollout.BUILDS["A"],
                  graph_id=graph["digest"], wait="recorded", input_digest=graph["input"]["input_digest"],
                  image=graph["input"]["spec"]["image"], fair=True, effective=dict(allow_internet_access=False),
                  memory_mib=8192, prepared_cache_verified=True, image_cache_reused=True, guest_cache_policy="natural",
                  service_cleanup=clean_service())
    (folder / "result.json").write_text(json.dumps(result))
    provenance.load_asb_runtime()
    import zero_residency
    inspected = []
    monkeypatch.setattr(zero_residency, "audit_zero_residency", lambda d, r: inspected.append((d, r)))
    monkeypatch.setattr(sampling, "physical_paths", lambda d, g, r: inspected.append((d, g, r)))
    monkeypatch.setattr(provenance, "portable", lambda g: pytest.fail("premature compilation"))
    data = tables(tmp_path, report_incomplete=True)
    assert inspected == [(folder, result), (folder, graph, result)]
    manifest = {r["graph"]: r for r in data["manifest"]}
    row = manifest.pop(label)
    assert row["status"] == "missing_frozen" and row["digest"] is None
    assert row["sample_digest"] == graph["digest"] and row["sample_paths"] == 1
    assert row["decisions"] == 2 and row["sample_tools"] == 1 and row["failed_tools"] == 0
    assert row["terminals"] == 1 and row["passed"] == 0 and "replay_paths" not in row
    observed, = data["sampled_paths"]
    assert observed["graph"] == label and observed["tools"] == 1 and observed["decisions"] == 2
    assert observed["roles"].split()[-1] == "submit"
    assert observed["submit_output_tokens"] == graph["turns"][path["id"]][-1]["inference"]["completion_tokens"]
    assert len(manifest) == 23 and all(r["status"] == "missing" for r in manifest.values())
    assert not data["sampling"] and not data["paths"] and not data["prefixes"]
    with pytest.raises(ValueError, match="upstream batch"):
        sampling.prepare_freeze(tmp_path)
    assert not (tmp_path / "frozen").exists()

    result["effective"]["allow_internet_access"] = True
    (folder / "result.json").write_text(json.dumps(result))
    invalid, = (r for r in tables(tmp_path, report_incomplete=True)["manifest"] if r["graph"] == label)
    assert invalid["status"] == "invalid_sample_or_export" and invalid["sample_digest"] is None
    assert "decisions" not in invalid and invalid["provider_receipts"] == 2


def test_retry_budget_and_single_graph_lease_without_rates():
    from evaluation.workloads.common.sampling.billing import check_schedule, queue_errors, reconcile

    label, entries = serial_ledger()
    schedule = []
    (group,), rejected = reconcile(label, entries, set(), schedule=schedule)
    assert not rejected and not group["stopped"] and group["retries"] == 1
    assert group["max_inflight"] == 1 and group["queued_ns"] == 34 and group["backoff_ns"] == 30
    assert group["held_usd"] == pytest.approx(entries[2]["usd"])
    entries[3]["rejection"] = {"message": "private"}
    error, = queue_errors(entries, [group])
    assert error == dict(graph=label, attempt=1, reservation=2, dispatch=1, status=429,
                         reason="rate_limit", canonical_bytes=388, elapsed_ns=10, retry_after_ns=30,
                         held_usd=round(group["held_usd"], 12))
    assert group["http_concurrency"] == 4 and group["rpm"] == group["tpm"] == group["limits_sha256"] is None
    with pytest.raises(ValueError, match="overlapping"):
        check_schedule([*schedule, (80, 82)])
    check_schedule([*schedule, (95, 102)])


def test_flash_unverified_json_usage_is_diagnostic_only():
    from evaluation.workloads.common.sampling import flash
    from evaluation.workloads.common.sampling.billing import flash_usage, queue_errors

    group = dict(start=1, graph="maven-rollout-tvcache", attempt=1, http_concurrency=4, decision_format=flash.FORMAT)
    shape = dict(prompt_tokens=628, completion_tokens=266, finish_reason="stop", private="untrusted")
    entries = [{}, dict(event="catalog"), dict(event="reserve", index=2, request_id="t1-1", attempt=1, started_ns=1),
               dict(event="unknown", reservation=2, status=200, error="JSONDecodeError", response_shape=shape,
                    finished_ns=3, retry_after_ns=0)]
    error, = queue_errors(entries, [group])
    assert error["reason"] == "JSONDecodeError" and error["request_id"] == "t1-1"
    assert error["reported_prompt_tokens"] == 628 and error["reported_completion_tokens"] == 266
    assert error["finish_reason"] == "stop" and error["json_issue"] is None
    shape.update(json_issue="fenced")
    assert next(queue_errors(entries, [group]))["json_issue"] == "fenced"
    shape.update(json_issue="syntax", json_expected="value", json_marker="tag", before_first_value=True)
    error, = queue_errors(entries, [group])
    assert error["json_marker"] == "tag" and error["before_first_value"] == 1
    shape.update(json_marker="untrusted", before_first_value="untrusted")
    assert "untrusted" not in str(next(queue_errors(entries, [group])))
    shape.update(json_issue="untrusted", finish_reason="untrusted", prompt_tokens="untrusted")
    assert "untrusted" not in str(next(queue_errors(entries, [group])))
    usage = flash_usage(entries[1:])
    assert usage["provider_unknown"] == 1 and usage["verified_tokens"] == 0 and usage["estimated_usd"] is None


def concurrent_ledger():
    """Four simultaneous decisions, two overlapping pauses and out-of-order settlements."""
    label, source = serial_ledger()
    entries = source[:2]

    def add(row, **fields):
        entries.append(dict(source[row], index=len(entries), **fields))

    for i in range(4):
        add(2, request_id=f"path{i}", started_ns=50+i, inflight=i+1)
    add(3, reservation=3, http_peak=4, finished_ns=60)
    add(3, reservation=5, http_peak=4, finished_ns=63, retry_after_ns=10)
    for slot in (4, 2):
        add(5, reservation=slot, request_id=entries[slot]["request_id"],
            http_peak=4, finished_ns=70-slot, provider_request_sha256=identity(slot))
    add(4, request_id="path3", started_ns=90)
    add(4, request_id="path1", started_ns=91, inflight=2)
    for slot in (11, 10):
        add(5, reservation=slot, request_id=entries[slot]["request_id"],
            http_peak=4, finished_ns=110-slot, provider_request_sha256=identity(slot))
    return label, entries


def test_overlapping_delays_apply_to_every_new_request_and_retry():
    from evaluation.workloads.common.sampling.billing import check_schedule, reconcile

    label, entries = concurrent_ledger()
    (group,), _ = reconcile(label, entries, set())
    assert not group["stopped"] and group["max_inflight"] == 4
    assert group["provider_receipts"] == 4 and group["retries"] == 2
    assert group["backoff_ns"] == 30 and group["queued_ns"] == 72
    assert group["held_usd"] == pytest.approx(2 * entries[2]["usd"])
    # An interrupted attempt retains the pause even after all workers finish.
    schedule = []
    (partial,), _ = reconcile(label, entries[:10], set(), schedule=schedule)
    assert partial["stopped"] and partial["retries"] == 0 and partial["inflight"] == 0
    with pytest.raises(ValueError, match="overlapping"):
        check_schedule([*schedule, (80, 82)])


@pytest.mark.parametrize("index,changes", [
    (3, dict(request_id="path0")), (3, dict(inflight=1)), (5, dict(started_ns=51)),
    (6, dict(http_peak=3)), (8, dict(finished_ns=62)), (10, dict(started_ns=80)),
    (10, dict(request_id="another", attempt=1, started_ns=80)),
    (11, dict(attempt=1)), (12, dict(http_peak=2)),
])
def test_reject_false_concurrency_or_early_dispatch(index, changes):
    from evaluation.workloads.common.sampling.billing import reconcile

    label, entries = concurrent_ledger()
    entries[index].update(changes)
    if index == 10:
        entries[13].update(request_id=entries[10]["request_id"])
    with pytest.raises(ValueError):
        reconcile(label, entries, set())


def test_invalid_decision_and_cancelled_siblings_are_not_transport_errors():
    from evaluation.workloads.common.sampling.billing import reconcile

    label, entries = concurrent_ledger()
    failed = entries[:6]
    for i in range(4):
        failed.append(dict(entries[6], index=len(failed), reservation=i+2, finished_ns=100+i,
                           status=200 if not i else None, retry_after_ns=0,
                           error="CancelledError" if i else "invalid shell header"))
    (group,), _ = reconcile(label, failed, set())
    assert group["unknown_header"] == group["unknown_http200"] == 1
    assert group["unknown_cancelled"] == 3 and group["unknown_transport"] == 0
    assert group["stopped"] and group["inflight"] == 0 and group["provider_unknown"] == 4
    assert group["held_usd"] == pytest.approx(sum(e["usd"] for e in entries[2:6]))


def test_fifth_slot_is_forbidden_and_cancellation_preserves_predebits():
    from evaluation.workloads.common.sampling.billing import reconcile

    label, entries = concurrent_ledger()
    pending = entries[:6]
    (group,), _ = reconcile(label, pending, set())
    assert group["stopped"] and group["inflight"] == 4
    assert group["held_usd"] == pytest.approx(4 * pending[2]["usd"])
    pending.append(dict(entries[5], index=6, request_id="fifth", inflight=5))
    with pytest.raises(ValueError, match="too many outstanding"):
        reconcile(label, pending, set())


@pytest.mark.parametrize("index,changes", [
    (1, dict(tpm=8000)), (1, dict(http_concurrency=1)), (2, dict(inflight=2)),
    (3, dict(status=None, error="SSLError")), (3, dict(status=None, error="CancelledError")),
    (3, dict(status=200)), (3, dict(error="quota")), (3, dict(retry_after_ns=0)), (5, dict(http_peak=2)),
    (4, dict(attempt=3)), (4, dict(prompt_sha256=identity("modified"))), (4, dict(started_ns=89)),
    (5, dict(finished_ns=90)),
])
def test_invalid_queue_evidence(index, changes):
    from evaluation.workloads.common.sampling.billing import reconcile

    label, entries = serial_ledger()
    entries[index].update(changes)
    with pytest.raises(ValueError):
        reconcile(label, entries, set())


def test_replay_host_requires_every_frozen_identity_without_private_data(tmp_path):
    """Use synthetic early submissions, including graphs with no fork and zero passes."""
    import asyncio
    import csv
    from evaluation.workloads.inputs import workload
    from evaluation.workloads.common.graphs.portable import portable
    from evaluation.workloads.common.sampling.rollout import Rollout
    from evaluation.workloads.common.graphs.rollout_inventory import approved, registration
    from evaluation.workloads.runner.engine import graph_id
    from evaluation.workloads.runner.events import canonical

    frozen = tmp_path / "frozen"
    frozen.mkdir()
    (tmp_path / "audit").mkdir()
    spec = registration(flash=False)
    rows = []
    for entry in spec:
        task, strategy = entry["task"], entry["strategy"]
        engine = Engine(strategy)
        engine.graph.update(task=task, input=workload(task))
        asyncio.run(Rollout(engine.graph, Provider(early=True))(engine))
        engine.graph["digest"] = graph_id(engine.graph)
        graph = portable(engine.graph)
        path = frozen / (entry["graph"] + ".json")
        path.write_bytes(canonical(graph) + b"\n")
        (frozen / (task + ".input.json")).write_bytes(canonical(graph["input"]))
        rows.append(dict(task=task, strategy=strategy, graph=entry["graph"], status="frozen",
                         http_concurrency=4, max_inflight=1, rpm="", tpm="", limits_sha256="", queued_ns=0,
                         input_digest=entry["input_digest"], registration_digest=identity(spec),
                         sample_digest=graph["sample_digest"], digest=graph["digest"]))
    def manifest(**first):
        with (tmp_path / "audit/manifest.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows([dict(rows[0], **first), *rows[1:]])

    for changes in (dict(http_concurrency=1), dict(max_inflight=0), dict(max_inflight=5),
                    dict(queued_ns=-1), dict(rpm=100)):
        manifest(**changes)
        with pytest.raises(ValueError, match="unverified"):
            approved(tmp_path)
    manifest(max_inflight=4)
    paths = approved(tmp_path)
    assert len(paths) == 24 and not (tmp_path / "upstream").exists()
    paths[-1].write_bytes(paths[-1].read_bytes() + b" ")
    with pytest.raises(ValueError, match="unverified"):
        approved(tmp_path)
