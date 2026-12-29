"""The rollout batch is indivisible. Replay only needs its audit and frozen inputs."""
import csv
import json
import re

from .flash import EFFORT, FORMAT, ORIGIN
from .inputs import workload
from .request_queue import HTTP_CONCURRENCY
from .rollout import WIDTHS, limits, provider_config
from .runner.events import canonical, check, identity
from .runner.policy import AGENT_TASKS
from .tasks.rollout import task_spec

FLASH_REGISTRATION = "flash-registration.json"
CODEX_REGISTRATION = "codex-registration.json"


def _provider(codex, flash):
    if codex:
        from .codex_provider import provider_config as cli_config
        check(not flash, "ambiguous rollout client")
        return cli_config()
    return provider_config(open_ended=flash)


def registration(*, codex=False, flash=None):
    """Default to the current Flash protocol. Explicit flash=False reads historical EPCC batches."""
    if flash is None:
        flash = not codex
    tasks = ("maven", *(t for t in AGENT_TASKS if t != "maven"))
    provider = _provider(codex, flash)
    rows = []
    for task in tasks:
        work, spec = workload(task), task_spec(task)
        if codex or flash:
            check(work["cwd"] == spec["cwd"] and work["spec"]["vcpu"] == 2
                  and work["spec"]["memory_mib"] == 8192, "unexpected rollout workload")
        for strategy, width in WIDTHS.items():
            rows.append(dict(task=task, strategy=strategy, graph=task + "-" + strategy,
                             input_digest=work["input_digest"], image=work["spec"]["image"]["digest"],
                             cwd=work["cwd"], contract=identity(spec), capacity=width,
                             limits=limits(strategy, open_ended=flash), max_attempts=5, **provider))
            if codex or flash:
                rows[-1].update(task_prompt_sha256=identity(spec["prompt"]), variant="A",
                                vcpu=2, memory_mib=8192, allow_internet_access=False)
    check(len(rows) == 24, "expected eight tasks and three rollout strategies")
    return rows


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


def check_registration(base, *, codex=False, flash=None):
    expected = registration(codex=codex, flash=flash)
    path = registration_path(base, expected)
    check(path.is_file() and canonical(json.loads(path.read_bytes())) == canonical(expected),
          "rollout registration changed")


def register(base, *, codex=False, flash=None):
    """Allow a restart with prior failed attempts and their original ledgers."""
    expected = registration(codex=codex, flash=flash)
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
    actual = [t["inference"] for t in turns]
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
    if flash:
        expected.update(response_model=config["response_model"], thinking="enabled", decision_format=config["decision_format"],
                        verified_tokens=graph["tokens"])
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
              and bool(row["reasoning_tokens"]) == bool(reported) and sum(reasoning) <= tokens <= usage["completion_tokens"]
              and confirmed <= int(row["effort_confirmed"]) <= count
              and (count > len(actual) or (confirmed == int(row["effort_confirmed"])
                   and len(reasoning) == reported and sum(reasoning) == tokens)), "unverified Flash reasoning usage")
        check(graph["origin"] == ORIGIN and usage["prompt_tokens"] + usage["completion_tokens"] == graph["tokens"]
              and abs(float(row["estimated_usd"]) - graph["estimated_usd"]) < 1e-8
              and int(row["provider_attempts"]) == int(row["provider_receipts"]) + int(row["provider_unknown"])
              and int(row["attempts"]) >= 1 and (int(row["attempts"]) > 1 or count == len(turns))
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


def approved(base):
    """Recheck all 24 graph identities on the replay host without reading raw traces."""
    from .runner.run import read_graph

    directory = base / "frozen"
    manifest = base / "audit/manifest.csv"
    check(manifest.is_file(), "missing rollout batch audit")
    with manifest.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    codex = bool(rows and rows[0].get("provider") == "codex-cli")
    flash = bool(rows and rows[0].get("provider") == "epcc" and rows[0].get("decision_format") == FORMAT)
    check(flash or not (base / FLASH_REGISTRATION).exists(), "incomplete Flash rollout batch audit")
    check(codex or not (base / CODEX_REGISTRATION).exists(), "incomplete Codex rollout batch audit")
    expected = registration(codex=codex, flash=flash)
    provider = _provider(codex, flash)
    check([r["graph"] for r in rows] == [e["graph"] for e in expected]
          and all(r["status"] == "frozen" for r in rows), "incomplete rollout batch audit")
    names = {e["graph"] + ".json" for e in expected} | {t + ".input.json" for t in AGENT_TASKS}
    check({p.name for p in directory.glob("*.json")} == names, "wrong frozen rollout inventory")
    receipt = identity(expected)
    paths = []
    for row, entry in zip(rows, expected, strict=True):
        task = entry["task"]
        path = directory / (entry["graph"] + ".json")
        graph = read_graph(path)
        check(row["registration_digest"] == receipt and row["http_concurrency"] == str(HTTP_CONCURRENCY)
              and 1 <= int(row["max_inflight"]) <= HTTP_CONCURRENCY and int(row["queued_ns"]) >= 0
              and (codex or flash or all(row[k] == "" for k in ("rpm", "tpm", "limits_sha256")))
              and graph["digests_only"] and graph["provider"] == provider and not graph["errors"]
              and row["task"] == task == graph["task"] and row["strategy"] == entry["strategy"] == graph["strategy"]
              and row["input_digest"] == entry["input_digest"] == graph["input"]["input_digest"]
              and graph["input"] == json.loads((directory / (task + ".input.json")).read_bytes())
              and row["sample_digest"] == graph["sample_digest"] and row["digest"] == graph["digest"]
              and path.read_bytes() == canonical(graph) + b"\n", "unverified rollout " + entry["graph"])
        if codex or flash:
            _trace_summary(row, graph, flash=flash)
        paths.append(path)
    return paths
