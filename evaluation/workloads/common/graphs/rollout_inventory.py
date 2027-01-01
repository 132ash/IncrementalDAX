"""The rollout batch is indivisible. Replay only needs its audit and frozen inputs."""
import csv
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import re
import secrets

from evaluation.workloads.common.sampling.flash import (
    EFFORT,
    FEEDBACK_RULES,
    FORMAT,
    MAVEN_SCHEDULE,
    SHARED_SCHEDULE,
    DESIGNED,
    FOUR_WAY,
    MAX_ATTEMPTS,
    ORIGIN,
    SHELL_NOTE,
    SHELL_POLICY,
)
from evaluation.workloads.inputs import ROLLOUT_GUEST, guest_size, rollout_workload, workload
from evaluation.workloads.common.sampling.request_queue import HTTP_CONCURRENCY
from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, PROTOCOL, SHARED_ORDER, WIDTHS, limits, provider_config
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.policy import BPO_TASKS
from evaluation.workloads.tasks.cython.contract import FAILED_CONTRACT
from evaluation.workloads.common.contracts import task_spec
from evaluation.workloads.common.sampling import derived

FLASH_REGISTRATION = "flash-registration.json"
CODEX_REGISTRATION = "codex-registration.json"
BPO_SCOPES = tuple(task + "-bpo" for task in BPO_TASKS if task != "c4") + tuple(derived.SCOPES)
PILOT_TASKS = ("maven", "c4", *FORK_SCOPES, *BPO_SCOPES)
_DEFAULT = object()


def _provider(codex, flash, *, native):
    check(not codex, "only EPCC rollout sampling is supported")
    return provider_config(open_ended=flash, native=native)


def registration(*, codex=False, flash=None, pilot=None, batch_id=None, shell_policy=None,
                 native=None, protocol=PROTOCOL, schedule=_DEFAULT, legacy_guest=False, legacy_probe=False,
                 continued_from=None):
    """Describe a batch. protocol=None reconstructs pre-v2 Flash receipts."""
    if flash is None:
        flash = not codex
    if not flash:
        protocol = None
    check(protocol in (None, PROTOCOL), "unknown rollout protocol")
    current = protocol == PROTOCOL
    if schedule is _DEFAULT:
        schedule = SHARED_SCHEDULE if current and not legacy_guest and pilot not in FORK_SCOPES else None
    shared = schedule in FOUR_WAY
    check(schedule is None or current and (pilot == "maven" and schedule == MAVEN_SCHEDULE
          or shared and pilot not in FORK_SCOPES and not legacy_guest),
          "unexpected rollout schedule")
    if continued_from is not None:
        check(pilot in derived.SCOPES and schedule == DESIGNED and re.fullmatch("[0-9a-f]{64}", continued_from),
              "expected a published BPO continuation")
    bpo_only = pilot in BPO_SCOPES and not continued_from
    check(not bpo_only or schedule == DESIGNED, "BPO screening requires manual design")
    check(schedule != DESIGNED or pilot == "c4" or pilot in BPO_SCOPES, "unsupported Codex design scope")
    fork_check = pilot in FORK_SCOPES
    if native is None:
        native = current or fork_check
    if current:
        check(native is True, "current rollout requires native tools")
        if shell_policy is None:
            shell_policy = SHELL_POLICY
        check(shell_policy == SHELL_POLICY, "wrong rollout shell policy")
        if pilot is None and batch_id is None:
            # A reproducible template only. register() assigns a fresh ID to each real batch.
            batch_id = "0" * 32
    else:
        check(type(native) is bool and (not native or pilot == "maven-fork"), "unexpected legacy native tools")
        check(pilot != "c4-fork", "C4 fork requires the current protocol")
        if fork_check:
            check(shell_policy == SHELL_POLICY, "missing Maven fork shell policy")
        if shell_policy is not None:
            check(pilot and shell_policy == SHELL_POLICY, "unknown pilot shell policy")
    if current or pilot is not None:
        check(isinstance(batch_id, str) and re.fullmatch("[0-9a-f]{32}", batch_id), "invalid Flash pilot or batch id")
    if pilot is None:
        check(current or batch_id is None, "unexpected pilot batch id")
        tasks = BPO_TASKS
    else:
        check(flash and not codex and pilot in PILOT_TASKS, "invalid Flash pilot registration")
        tasks = (derived.SCOPES.get(pilot, pilot.removesuffix("-fork").removesuffix("-bpo")),)
    provider = _provider(codex, flash, native=native)
    rows = []
    for task in tasks:
        work = rollout_workload(task) if current and not legacy_guest else workload(task)
        spec = task_spec(task, legacy_probe=legacy_probe)
        if codex or flash:
            check(work["cwd"] == spec["cwd"], "unexpected rollout workload")
        for strategy in (("rollout-bpo",) if fork_check or bpo_only else SHARED_ORDER if shared else WIDTHS):
            rows.append(dict(task=task, strategy=strategy, graph=task + "-" + strategy,
                             input_digest=work["input_digest"], image=work["spec"]["image"]["digest"],
                             cwd=work["cwd"], contract=identity(spec), capacity=4 if shared else WIDTHS[strategy],
                             limits=limits(strategy, open_ended=flash, scope=pilot, protocol=protocol, schedule=schedule, task=task),
                             max_attempts=MAX_ATTEMPTS if flash else 5, **provider))
            if codex or flash:
                rows[-1].update(task_prompt_sha256=identity(spec["prompt"]), variant="A",
                                vcpu=work["spec"]["vcpu"], memory_mib=work["spec"]["memory_mib"],
                                allow_internet_access=False)
            if flash:
                rows[-1].update(require_reasoning_evidence=False, feedback_rules_sha256=identity(FEEDBACK_RULES))
            if pilot is not None:
                rows[-1].update(scope=pilot)
            if continued_from:
                rows[-1]["continued_from"] = continued_from
            if batch_id is not None:
                rows[-1].update(batch_id=batch_id)
            if shell_policy:
                rows[-1].update(shell_policy=shell_policy, shell_note_sha256=identity(SHELL_NOTE))
            if current:
                rows[-1].update(protocol=protocol, native=True)
            if schedule:
                rows[-1].update(schedule=schedule)
    check(len(rows) == (1 if fork_check or bpo_only else 3 if pilot else 3 * len(BPO_TASKS)), "unexpected rollout scope")
    return rows


def _scope(first):
    """Only a named pilot can select a smaller inventory. Never infer one from the row count."""
    # The portable manifest includes the input digest but not the VM dimensions.
    legacy = (first.get("protocol") == PROTOCOL
              and first.get("input_digest") == workload(first["task"])["input_digest"])
    return dict(pilot=first.get("scope"), continued_from=first.get("continued_from"), batch_id=first.get("batch_id"), shell_policy=first.get("shell_policy"),
                native=first.get("response_format") == "tool_calls", protocol=first.get("protocol"),
                schedule=first.get("schedule"), legacy_guest=legacy,
                legacy_probe=first.get("contract") == FAILED_CONTRACT)


def expected_registration(base, *, codex=False, flash=None):
    path = base / FLASH_REGISTRATION
    options = {}
    if not codex and flash is not False and path.is_file():
        stored = json.loads(path.read_bytes())
        check(isinstance(stored, list) and stored and isinstance(stored[0], dict), "invalid Flash registration")
        options = _scope(stored[0])
    expected = registration(codex=codex, flash=flash, **options)
    # Pre-fix single-graph attempts all stopped before freezing. Reconstruct
    # their stricter comparison exactly when auditing the original failures.
    if (options.get("pilot") in BPO_SCOPES
            and options["pilot"] not in derived.SCOPES and stored[0]["limits"].get("prefix") == "raw"):
        expected[0]["limits"]["prefix"] = "raw"
    return expected


def check_binding(graph, expected):
    """Validate the registered scope and protocol on both raw and frozen inputs."""
    first = expected[0]
    if first.get("continued_from"):
        if graph["strategy"] == "rollout-bpo":
            # The pre-existing registration and all BPO bytes remain immutable.
            if graph.get("digests_only"):
                check(graph["digest"] == first["continued_from"], "wrong continuation anchor")
            expected = [{k: v for k, v in first.items() if k != "continued_from"}]
        else:
            check(graph.get("continued_from") == first["continued_from"], "wrong continuation source")
    check(graph.get("schedule") == first.get("schedule"), "foreign rollout schedule")
    if first.get("schedule") in FOUR_WAY:
        check(graph.get("capacity") == 4, "wrong shared rollout width")
    if _scope(first)["native"]:
        check(graph.get("native") is True, "missing native pilot protocol")
    else:
        check("native" not in graph, "unexpected native pilot protocol")
    if "protocol" in first:
        check(graph.get("protocol") == first["protocol"], "wrong rollout protocol")
        check(any(row["task"] == graph.get("task") and row["input_digest"] == graph.get("input", {}).get("input_digest")
                  for row in expected), "wrong registered rollout input")
    else:
        check("protocol" not in graph, "unexpected rollout protocol")
    if first.get("scope") in (*FORK_SCOPES, *derived.SCOPES):
        check(graph.get("scope") == first["scope"], "foreign pilot trajectory")
    else:
        check("scope" not in graph, "unexpected engineering trajectory")
    if "batch_id" in first:
        check(graph.get("registration_digest") == identity(expected)
              and graph.get("shell_policy") == first.get("shell_policy")
              and any(all(graph.get(k) == row[k] for k in ("task", "strategy", "limits")) for row in expected),
              "foreign pilot trajectory or batch")
    else:
        check("registration_digest" not in graph, "pilot trajectory outside its batch")


def registration_path(base, expected):
    """A prior one-slot registration remains immutable, including the task order."""
    original, resume = base / "registration.json", base / "registration-resume.json"
    cli = base / CODEX_REGISTRATION
    current = base / FLASH_REGISTRATION
    if expected[0].get("decision_format") == FORMAT:
        check(not any(p.exists() for p in (cli, original, resume, base / "cli")), "cannot mix Flash and old batches")
        return current
    check(not current.exists() and not (base / "flash").exists(), "cannot mix Flash and old batches")
    if expected[0]["provider"] == "codex-cli":
        check(not original.exists() and not resume.exists(), "cannot mix Codex and EPCC batches")
        return cli
    check(not cli.exists(), "cannot mix Codex and EPCC batches")
    if original.exists():
        prior = json.loads(original.read_bytes())
        if prior == [dict(row, http_concurrency=1) for row in expected]:
            return resume
        check(prior == expected, "rollout registration changed")
    check(not resume.exists(), "unexpected resume registration")
    return original


def check_registration(base, *, codex=False, flash=None, online=False):
    expected = expected_registration(base, codex=codex, flash=flash)
    path = registration_path(base, expected)
    check(path.is_file() and canonical(json.loads(path.read_bytes())) == canonical(expected),
          "rollout registration changed")
    if online:
        check(expected[0]["contract"] != FAILED_CONTRACT, "invalid archived Cython probe")
        scope = expected[0].get("scope")
        if scope in BPO_SCOPES:
            check(expected[0]["limits"]["prefix"] != "raw", "old BPO prefix registration is offline only")
        check(scope not in derived.REPLACED, f"use {derived.REPLACED.get(scope)}")
        check(expected[0].get("protocol") == PROTOCOL, "historical rollout registration is offline only")
        check(all(guest_size(r) == ROLLOUT_GUEST for r in expected),
              "historical guest size is offline only, register a new 1x4096 batch")
        check(expected[0].get("scope") in FORK_SCOPES or expected[0].get("schedule") in FOUR_WAY,
              "historical rollout schedule is offline only")
    return expected


def register(base, *, codex=False, flash=None, pilot=None, design=False):
    """Allow a restart with prior failed attempts and their original ledgers."""
    check(pilot not in derived.REPLACED, f"use {derived.REPLACED.get(pilot)}")
    if not codex and flash is not False and (base / FLASH_REGISTRATION).exists():
        expected = check_registration(base, flash=True, online=True)
        check(expected[0].get("scope") == pilot and (expected[0].get("schedule") == DESIGNED) == design,
              "rollout registration changed")
        return
    expected = registration(codex=codex, flash=flash, pilot=pilot,
                            schedule=DESIGNED if design else _DEFAULT,
                            batch_id=secrets.token_hex(16) if not codex and flash is not False else None)
    if pilot in derived.SCOPES:
        derived.load(base, expected[0])
    path = registration_path(base, expected)
    if path.exists():
        check_registration(base, codex=codex, flash=flash)
        return
    if path.name in (CODEX_REGISTRATION, FLASH_REGISTRATION):
        check(not any(p for name in ("failed", "costs") for p in (base / "upstream" / name).glob("*"))
              and not any((base / ("cli" if codex else "flash")).glob("*"))
              and not (base / "audit").exists(), "expected a new batch without prior attempts")
    check(not any((base / "upstream/sample").glob("*")) and not any((base / "frozen").glob("*")),
          "cannot register after sampling successes or freezing")
    with path.open("xb") as out:
        out.write(canonical(expected) + b"\n")


def _trace_summary(row, graph, *, flash):
    """Check the portable portion of the audit, including held debits for failed calls."""
    config = graph["provider"]
    turns = [t for seq in graph["turns"].values() for t in seq]
    actual = [t["inference"] for t in turns if "inference" in t]
    complete = graph["scores"]
    tools = sum(t["role"] != "submit" for t in turns)
    replay = [p for w in graph["waves"] for p in w["paths"]]
    failed = sum(len(p.get("traces", [p["id"]])) for p in replay
                 for o in p["ops"] if o["kind"] == "TOOL" and o["status"] != 0)
    expected = dict(provider=config["provider"], model=config["model"],
                    reasoning_effort=config["reasoning_effort"], sample_paths=len(graph["turns"]),
                    replay_paths=len(replay), decisions=len(turns), sample_tools=tools, failed_tools=failed,
                    catalog_digest=graph.get("catalog_digest", ""),
                    terminals=len(complete), passed=sum(s["passed"] for s in complete.values()))
    if graph.get("schedule") in FOUR_WAY:
        extras = graph.get("supplements", [])
        extra_tools = [o for p in extras for o in p["ops"] if o["kind"] == "TOOL"]
        expected.update(reused=len(turns)-len(actual), supplements=len(graph.get("requests", [])), supplement_tools=len(extra_tools),
                        failed_tools=failed + sum(o["status"] != 0 for o in extra_tools))
    if "natural" in graph:
        expected["failed_tools"] += sum(o["kind"] == "TOOL" and o["status"] != 0 for o in graph["natural"]["ops"])
    if graph.get("scope") in FORK_SCOPES:
        # read_graph already verified the single save and both working successors.
        expected.update(complete=1, no_fork=0)
    if flash:
        if "protocol" in graph:
            expected.update(protocol=graph["protocol"], native=True)
        expected.update(response_model=config["response_model"], thinking="enabled", decision_format=config["decision_format"],
                        response_format=config["response_format"], format_sha256=config["format_sha256"],
                        require_reasoning_evidence=False, verified_tokens=graph["tokens"])
    else:
        expected.update(cli_version=config["cli_version"], budget_tokens=graph["tokens"], estimated_usd="", underlying_requests="")
    check(all(row.get(k) == str(v) for k, v in expected.items())
          and all(re.fullmatch("[a-f0-9]{64}", row.get(k, "")) for k in ("ledger_sha256", "result_sha256")),
          "unverified Flash sample summary" if flash else "unverified Codex sample summary")
    usage = {k: int(row[k]) for k in ("prompt_tokens", "completion_tokens", "cache_hit_tokens")}
    verified = {k: sum(m[k] for m in actual) for k in usage}
    if flash:
        count = int(row["provider_receipts"])
        confirmed = sum(m["effort_observed"] == EFFORT for m in actual)
        reasoning = [m["reasoning_tokens"] for m in actual if m["reasoning_tokens"] is not None]
        reported = int(row["reasoning_receipts"])
        tokens = int(row["reasoning_tokens"]) if reported else 0
        check(count >= len(actual) and len(reasoning) <= reported <= count
              and bool(row["reasoning_tokens"]) == bool(reported)
              and sum(reasoning) <= tokens <= usage["completion_tokens"]
              and confirmed <= int(row["effort_confirmed"]) <= count
              and (count > len(actual) or (confirmed == int(row["effort_confirmed"])
                   and len(reasoning) == reported and sum(reasoning) == tokens)), "unverified Flash reasoning usage")
        check(graph["origin"] == ORIGIN and usage["prompt_tokens"] + usage["completion_tokens"] == graph["tokens"]
              and abs(float(row["estimated_usd"]) - graph["estimated_usd"]) < 1e-8
              and int(row["provider_attempts"]) == int(row["provider_receipts"]) + int(row["provider_unknown"])
              and int(row["attempts"]) >= 1 and (int(row["attempts"]) > 1 or count == len(actual))
              and int(row["max_inflight"]) <= int(row["provider_attempts"])
              and 0 <= int(row["retries"]) <= int(row["provider_unknown"]) and int(row["backoff_ns"]) >= 0
              and all(usage[k] >= verified[k] for k in usage)
              and (int(row["attempts"]) > 1 or usage == verified)
              and usage["cache_hit_tokens"] <= usage["prompt_tokens"], "unverified Flash usage")
        return
    check(graph["origin"] == "codex-cli" and graph["estimated_usd"] is None, "wrong subscription receipt")
    check(int(row["attempts"]) >= 1 and all(usage[k] >= verified[k] for k in usage)
          and (int(row["attempts"]) > 1 or usage == verified)
          and row["model_observed"] in ("", config["model"])
          and 0 <= int(row["retries"]) <= int(row["provider_unknown"]) and int(row["backoff_ns"]) >= 0
          and usage["cache_hit_tokens"] <= usage["prompt_tokens"]
          and 0 < usage["prompt_tokens"] + usage["completion_tokens"] <= graph["tokens"] <= 20000000
          and graph["tokens"] == usage["prompt_tokens"] + usage["completion_tokens"] + int(row["held_tokens"])
          and int(row["held_tokens"]) == int(row["provider_unknown"]) * config["reserve_tokens"]
          and int(row["max_inflight"]) <= int(row["cli_calls"]) == int(row["provider_attempts"])
          and int(row["cli_calls"]) == int(row["provider_receipts"]) + int(row["provider_unknown"])
          and int(row["provider_receipts"]) >= len(turns) and int(row["provider_unknown"]) >= 0,
          "unverified Codex usage")


def control_receipt(graph, manifest):
    """Bind the executed TVCache tree separately from all three model-sampling rows."""
    from evaluation.workloads.tasks.maven.maven_prefix import branch_depths
    from evaluation.workloads.common.graphs.suffix import leaves

    control = graph["control"]
    paths = [p for wave in graph["waves"] for p in wave["paths"]]
    tools = [len(p["traces"]) for p in paths for op in p["ops"] if op["kind"] == "TOOL"]
    solo = leaves(graph)
    check(solo and sum(tools) > len(tools), "no shared Maven prefix or terminal fork")
    return dict(profile=control["profile"], registration_digest=graph["registration_digest"],
                manifest_sha256=sha256(manifest).hexdigest(), base_digest=control["base_digest"],
                digest=graph["digest"], trace_digest=control["trace_digest"], result_digest=control["result_digest"],
                plan_digest=control["plan_digest"], replaced_inspections=control["replaced_inspections"],
                logical_tools=sum(tools), replay_tools=len(tools), replay_paths=len(paths),
                frontier=[len(w["paths"]) for w in graph["waves"]], solo_paths=len(solo), leaves=solo,
                branch_depths=branch_depths(graph["waves"]),
                saves=sum(bool(p["save"]) for p in paths), forks=sum(p["parent"] is not None for p in paths))


def edited_tool(graph):
    """read_graph already verified the executable digest, including the private edit record."""
    if graph["task"] == "xarrayclean":
        from evaluation.workloads.tasks.xarray import pipeline as policy
        branch, step = "b0p2", 9
    else:
        check(graph["task"] == "cython", "unexpected BPO tool edit")
        from evaluation.workloads.tasks.cython import functions as policy
        branch, step = "b1p0", 3
    edit = graph["tool_edit"]
    path = graph["waves"][-1]["paths"][2]
    check(graph["digest"] == policy.REVISED and edit["source"] == policy.GRAPH
          and path["id"] == edit["branch"] == branch and edit["tool"] == step,
          "unregistered BPO tool edit")
    return path["ops"][step-1]


def sampling_view(graph):
    """Use the recorded sampling status for the private decision and billing audit only."""
    view = deepcopy(graph)
    op = edited_tool(view)
    edit = view.pop("tool_edit")
    view["digest"] = edit["source"]
    op.clear()
    op.update(edit["original"])
    return view


def approved(base, *, scope=None):
    return list(approved_inventory(base, scope=scope))


def approved_inventory(base, *, scope=None):
    """Rebuild the entire registered inventory on the replay host without reading private traces."""
    from evaluation.workloads.runner.run import read_graph

    directory = base / "frozen"
    manifest = base / "audit/manifest.csv"
    check(manifest.is_file(), "missing rollout batch audit")
    manifest_bytes = manifest.read_bytes()
    rows = list(csv.DictReader(StringIO(manifest_bytes.decode(), newline="")))
    control = base / "audit/control.json"
    controlled = control.exists()
    codex = bool(rows and rows[0].get("provider") == "codex-cli")
    flash = bool(rows and rows[0].get("provider") == "epcc" and rows[0].get("decision_format") == FORMAT)
    check(flash or not (base / FLASH_REGISTRATION).exists(), "incomplete Flash rollout batch audit")
    check(codex or not (base / CODEX_REGISTRATION).exists(), "incomplete Codex rollout batch audit")
    expected = registration(codex=codex, flash=flash, **(_scope(rows[0]) if rows else {}))
    first = expected[0]
    check(scope is None or scope == first.get("scope", "full"), "wrong rollout scope")
    if controlled:
        check(first.get("schedule") == MAVEN_SCHEDULE and first.get("scope") == "maven"
              and not (base / FLASH_REGISTRATION).exists() and control.is_file() and not control.is_symlink(),
              "unexpected Maven prefix control")
    if flash and (base / FLASH_REGISTRATION).exists():
        check(check_registration(base, flash=True) == expected, "foreign rollout batch")
    provider = _provider(codex, flash, native=_scope(first)["native"])
    check([r["graph"] for r in rows] == [e["graph"] for e in expected]
          and all(r["status"] == "frozen" for r in rows), "incomplete rollout batch audit")
    names = {e["graph"] + ".json" for e in expected} | {e["task"] + ".input.json" for e in expected}
    check({p.name for p in directory.glob("*.json")} == names, "wrong frozen rollout inventory")
    receipt = identity(expected)
    graphs = {}
    prior = {}
    for row, entry in zip(rows, expected, strict=True):
        task = entry["task"]
        path = directory / (entry["graph"] + ".json")
        graph = graphs[path] = read_graph(path)
        check(path.read_bytes() == canonical(graph) + b"\n", "unverified noncanonical rollout " + entry["graph"])
        # Check the executable digest before reversing any edit for the sampling audit.
        if task == "xarrayclean":
            from evaluation.workloads.tasks.xarray import pipeline
            check(graph["digest"] != pipeline.GRAPH, "retired Xarray BPO, use the bounded graph")
        check_binding(graph, expected)
        unmetered = False
        if graph.get("schedule") in FOUR_WAY:
            from evaluation.workloads.common.sampling.shared import check_sources
            from evaluation.workloads.common.sampling.billing import is_unmetered_tv
            check_sources(graph, prior.setdefault(task, {}))
            prior[task][graph["strategy"]] = graph
            unmetered = is_unmetered_tv(graph)
            if unmetered:
                check(all(int(row[k]) == 0 for k in ("provider_attempts", "provider_receipts", "provider_unknown",
                          "verified_tokens", "retries", "backoff_ns", "queued_ns")) and float(row["estimated_usd"]) == 0,
                      "unexpected usage for shared TVCache")
        check(("control" in graph) == (controlled and entry["strategy"] == "rollout-tvcache"),
              "unpaired Maven prefix control")
        if "control" in graph:
            from evaluation.workloads.tasks.maven.maven_prefix import original
            check(control.read_bytes() == canonical(control_receipt(graph, manifest_bytes)) + b"\n",
                  "unverified Maven prefix control")
            # Model decisions, usage and the unchanged manifest belong to the original tree.
            source = original(graph)
            check("control" not in source and source["digest"] == graph["control"]["base_digest"]
                  and source["digest"] != graph["digest"], "wrong Maven prefix source")
            check_binding(source, expected)
            graph = source
        if "tool_edit" in graph:
            graph = sampling_view(graph)
        if "presentation" in graph:
            check(row.get("presentation_digest") == identity(graph["presentation"]), "unbound Maven log reader")
        check(row.get("clock_profile") == graph.get("clock_profile"),
              "different offline comparison")
        if "clock_profile" in graph:
            check("protocol" not in first and first.get("scope") == "maven-fork"
                  and row.get("base_digest") == graph["base_digest"]
                  and row["base_digest"] != graph["digest"], "missing original fork digest")
        check(row.get("guest_profile") == graph.get("guest_profile"), "different guest inventory comparison")
        if "guest_profile" in graph:
            from evaluation.workloads.common.graphs.portable import verify_guest_projection
            check(row.get("base_digest") == graph["base_digest"], "different initial inventory")
            verify_guest_projection(graph)
        check(_scope(row) == _scope(entry), "mixed rollout scopes or batch ids")
        check(row["registration_digest"] == receipt and row["http_concurrency"] == str(HTTP_CONCURRENCY)
              and (int(row["max_inflight"]) == 0 if unmetered else 1 <= int(row["max_inflight"]) <= HTTP_CONCURRENCY)
              and int(row["queued_ns"]) >= 0
              and (codex or flash or all(row[k] == "" for k in ("rpm", "tpm", "limits_sha256")))
              and graph["digests_only"] and graph["provider"] == provider and not graph["errors"]
              and row["task"] == task == graph["task"] and row["strategy"] == entry["strategy"] == graph["strategy"]
              and row["input_digest"] == entry["input_digest"] == graph["input"]["input_digest"]
              and graph["input"] == json.loads((directory / (task + ".input.json")).read_bytes())
              and row["sample_digest"] == graph["sample_digest"] and row["digest"] == graph["digest"],
              "unverified rollout " + entry["graph"])
        if codex or flash:
            _trace_summary(row, graph, flash=flash)
    return graphs
