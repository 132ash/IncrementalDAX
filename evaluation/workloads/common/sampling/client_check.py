"""Exercise real, multi-turn Flash sessions separately from the registered eight tasks."""
import asyncio
from collections import Counter
import os
import re

from evaluation.workloads.common.sampling import flash
from evaluation.workloads.inputs import guest_size, rollout_workload, workload
from evaluation.workloads.isolation import isolate_service
from evaluation.workloads.common.sampling.request_queue import HTTP_CONCURRENCY, RequestQueue, sampling_lease
from evaluation.workloads.common.sampling.rollout import ShellSession, interpret, observation, verdict, wait
from evaluation.workloads.runner.engine import Engine, validate
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.common.contracts import shell_spec, task_spec
from evaluation.workloads.common.replay.replay import check_capture
from evaluation.workloads.common.sampling.provenance import physical_paths
from evaluation.workloads.common.sampling.provenance import clean, read, rollout
from evaluation.workloads.common.sampling.billing import check_schedule, flash_costs, flash_ledger
from evaluation.workloads.common.sampling.release import release_cases

LABEL = "client-check"
MAVEN = "maven-check"
SPEC = shell_spec(workload("maven")["cwd"], dict(
    prompt="""In the initial project directory deliver python3 modules.py PREFIX. Read the actual
root pom.xml. Print a JSON array of its direct module names beginning with PREFIX in document
order. Exclude profiles. Support an empty prefix and no matches. Demonstrate and verify your CLI
on this checkout. Work only on this small utility. No build or dependency installation is needed.""",
    files=["modules.py"], checks="all prefix missing", body="""
from xml.etree import ElementTree as ET
names = [node.text.strip() for node in ET.parse('pom.xml').findall('./{*}modules/{*}module')]
for key, prefix in [('all', ''), ('prefix', names[0][:6]), ('missing', 'absent-module-')]:
    proc = run('python3', 'modules.py', prefix)
    passed[key] = proc.returncode == 0 and not proc.stderr and json.loads(proc.stdout) == [
        name for name in names if name.startswith(prefix)]
"""))


def registration(*, archived=None, maven=False, protocol=flash.PROTOCOL):
    check(not (maven and archived), "no archived Maven validation protocol")
    if archived:
        protocol = None
    check(protocol in (None, flash.PROTOCOL), "changed client check protocol")
    native = protocol == flash.PROTOCOL
    rules = {} if archived else dict(feedback_rules_sha256=identity(flash.FEEDBACK_RULES))
    if native:
        rules.update(protocol=protocol, native=True, stable_note_sha256=identity(flash.STABLE_NOTE),
                     review_policy=flash.AUTO_REVIEW, resolver_options="attempts:0")
    if native or maven:
        rules.update(shell_policy=flash.SHELL_POLICY, shell_note_sha256=identity(flash.SHELL_NOTE))
    return dict(purpose=MAVEN if maven else LABEL, provider=flash.config(archived=archived, native=native),
                input=workload("maven") if archived else rollout_workload("maven"),
                contract=task_spec("maven") if maven else SPEC, variant="A", allow_internet_access=False,
                width=1 if maven else HTTP_CONCURRENCY, max_attempts=flash.MAX_ATTEMPTS, **rules)


async def collect(base, queue, key, settings):
    label, width = settings["purpose"], settings["width"]
    native = settings.get("native", False)
    work, target, case = await ready(base / "upstream/target.json", "maven", "A", rollout=True)
    check(work == settings["input"], "unexpected validation input")
    client = flash.client(base / "check.jsonl", label, queue, pool=isolate_service(HTTP_CONCURRENCY), key=key,
                          native=native)
    trace = dict(schema=1, strategy=label, task=label, input=work, waves=[], capacity=width, origin=flash.ORIGIN)
    if native:
        trace.update(protocol=settings["protocol"], native=True, shell_policy=settings["shell_policy"],
                     registration_digest=identity(settings))
    session = ShellSession(trace, client, settings["contract"])
    trace["record_type"] = "rollout-check" if native else label  # Never a raw batch sample or replay graph.
    out = base / "check"

    async def solve(path):
        await session.path(path, stop=None)
        await session.finish(path)

    async def sample(engine):
        try:
            paths = await engine.wave([(f"c{i}", None, solve) for i in range(width)])
            await engine.close_wave(paths)
            trace.update(tokens=client.tokens, estimated_usd=client.cost)
        except BaseException:
            (out / "failed-events.json").write_bytes(canonical(engine.rows))
            (out / "partial.json").write_bytes(canonical(dict(trace=trace, wave=engine.current)))
            raise

    def factory(backend, _):
        return Engine(backend, out, trace, run=sample, wait="recorded")

    result = await load_asb_runtime().run_case(case, work, dict(mode="campaign"), target, out, engine_factory=factory)
    clean(result)
    check(result["status"] == "PASS", "client check interrupted, inspect private receipts")


def run(base, *, maven=False):
    key = os.environ.pop("EPCC_API_KEY", "").strip()
    check(key and not any(c.isspace() for c in key), "missing EPCC credential")
    with sampling_lease() as state:
        check({p.name for p in base.iterdir()} <= {"upstream", "flash"} and (base / "upstream/target.json").is_file()
              and not (base / "upstream/sample").exists(), "expected independent prepared check batch")
        settings = registration(maven=maven)
        label = settings["purpose"]
        with (base / "client-registration.json").open("xb") as f:
            f.write(canonical(settings) + b"\n")
        if not (base / "flash/probe.jsonl").exists():
            probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(state), key=key, native=True)
            asyncio.run(probe.decide(flash.NATIVE_PROBE, "probe"))
        flash.verify_probe(base, native=True)
        try:
            asyncio.run(collect(base, RequestQueue(state), key, settings))
        finally:
            if (base / "check/result.json").is_file():
                release_cases(base, label, [(label, base / "check", settings["input"]["input_digest"])],
                              allow_failure=True)


def checked_transport(record):
    """The previous validation remains reproducible offline. Never select a transport for a live run."""
    if record == registration(archived=flash.TEXT_TURNS):
        return flash.TEXT_TURNS
    expected = registration(maven=record.get("purpose") == MAVEN, protocol=record.get("protocol"))
    if record.get("input") == workload("maven"):
        expected["input"] = workload("maven")
    if "protocol" in record:
        check(record == expected and record.get("native") is True, "changed client check")
        return None
    if "shell_policy" not in record:
        expected.pop("shell_policy", None)
        expected.pop("shell_note_sha256", None)
    if "feedback_rules_sha256" not in record:
        # Old independent checks are readable only with their original prompt and body hashes.
        del expected["feedback_rules_sha256"]
    check(record == expected, "changed client check")
    return None


def report(base):
    """Reconcile dispatches, observations, shell state and delivery without accessing the provider."""
    record = read(base / "client-registration.json")
    archived = checked_transport(record)
    native = record.get("native", False)
    flash.verify_probe(base, archived=archived, native=native)
    seen, schedule = set(), []
    row = dict(response_format=record["provider"].get("response_format"))
    flash_ledger("probe", rollout.rows(base / "flash/probe.jsonl"), seen, schedule, row, [], archived=archived)
    return verify_sessions(base, seen, schedule, record, archived=archived)


def verify_sessions(base, seen, schedule, settings, *, archived):
    label, width, spec = settings["purpose"], settings["width"], settings["contract"]
    maven = label == MAVEN
    native = settings.get("native", False)
    totals, errors = {}, []
    entries = rollout.rows(base / "check.jsonl")
    if native:
        check(all("reviewed_sha256" in e for e in entries if e["event"] == "resume"),
              "missing reviewed client journal")
        totals.update(response_format=settings["provider"]["response_format"], protocol=settings["protocol"],
                      shell_policy=settings["shell_policy"], review_policy=settings["review_policy"],
                      registration_sha256=identity(settings), replay_checked=False)
    groups = flash_ledger(label, entries, seen, schedule, totals, errors, archived=archived)
    check_schedule(schedule)
    check(len(groups) == 1 and not groups[0]["stopped"], "interrupted client check")
    out = base / "check"
    trace, result = read(out / "trajectory.json"), read(out / "result.json")
    clean(result)
    validate(trace)
    check(result["status"] == "PASS" and result["variant"] == "A" and result["build_id"] == rollout.BUILDS["A"]
          and "schedule" not in trace and trace.get("protocol") == settings.get("protocol")
          and trace.get("native") is settings.get("native")
          and (not native or trace.get("registration_digest") == identity(settings))
          and trace.get("shell_policy") == settings.get("shell_policy")
          and result["effective"]["allow_internet_access"] is False and result["graph_id"] == trace["digest"]
          and trace["record_type"] == ("rollout-check" if native or maven else label)
          and trace["strategy"] == trace["task"] == label
          and trace["input"] == settings["input"] and trace["contract"] == identity(spec) and not trace["errors"]
          and trace["capacity"] == len(result["evidence"]["vms"]) == width and totals["max_inflight"] <= width
          and all(guest_size(v) == guest_size(settings["input"]["spec"]) for v in result["evidence"]["vms"]),
          "unexpected validation environment")
    flash_costs(trace, entries, groups, archived=archived)
    physical_paths(out, trace, result)
    wave, = trace["waves"]
    names = {f"c{i}" for i in range(width)}
    check(not wave["release"] and trace["turns"].keys() == trace["scores"].keys() == trace["endings"].keys() == names,
          "changed independent path ledger")
    if native or maven:
        released = read(base / "upstream/released" / (label + ".json"))
        rollout.clean(released["prepared"]["cleanup"])
        check(result["backend"] == "agentenv-upstream" and result["wait"] == "recorded"
              and result["input_digest"] == settings["input"]["input_digest"] and result["prepared_cache_verified"]
              and released["results"] == {label: identity(result)}
              and released["prepared"]["root"] == result["prepared_cache_root"], "wrong check run or release")
    counts, seen = [], set()
    multiline = failed = verified = 0
    for i, path in enumerate(wave["paths"]):
        name, history = path["id"], []
        check(name == f"c{i}" and path["parent"] is None and not path["save"], "unexpected validation branch")
        if native:
            for op in path["ops"]:
                if op["kind"] != "WAIT":
                    check_capture(op["feedback"], schedule=trace.get("schedule"))
                if op["kind"] == "TOOL":
                    check(type(op["feedback"].get("subshell")) is bool, "missing shell guard evidence")
        ops = iter(path["ops"])
        turns = trace["turns"][name]
        for number, turn in enumerate(turns, 1):
            query = flash.prompt(spec, history, 1, None, None, legacy_feedback="feedback_rules_sha256" not in settings,
                                 shell_policy=settings.get("shell_policy"), protocol=settings.get("protocol"))
            check(next(ops) == wait(turn["inference"], number) and turn["stage"] == 1
                  and not turn["hint"] and not turn["adopt"], "unexpected decision")
            if turn["role"] == "submit":
                check(number == len(turns), "decision after submit")
                answer = dict(submit=True)
            else:
                op = next(ops)
                check(op["kind"] == "TOOL" and op["role"] == turn["role"], "wrong operation")
                answer = dict(role=op["role"], command=op["command"])
                multiline += "\n" in op["command"]
                failed += op["feedback"]["exit_code"] != 0
                history.append(observation(op, open_ended=True))
            interpret(answer, None)
            flash.check_receipt(turn["inference"], answer, f"{name}-{number}", seen, query,
                                archived=archived, native=native)
        artifact, verify = ops
        score = verdict(verify["feedback"])
        digest = artifact["feedback"]["stdout"].strip()
        keys = {"script", "info", "debug", "stderr"} if maven else {"all", "prefix", "missing"}
        check(turns[-1]["role"] == "submit" and trace["endings"][name] == "submitted"
              and artifact["kind"] == "ARTIFACT" and artifact["command"] == spec["artifact"]
              and artifact["feedback"]["exit_code"] == 0 and re.fullmatch(r"[0-9a-f]{64}|ABSENT", digest)
              and verify["kind"] == "VERIFY" and verify["command"] == spec["verify"]
              and all(op["stdin"] == "" and op["timeout"] == 900 for op in path["ops"] if op["kind"] != "WAIT")
              and trace["scores"][name] == score and score["checks"].keys() == keys,
              "invalid submission, artifact or verification")
        passed = bool(history) and digest != "ABSENT" and score["passed"]
        if maven:
            from evaluation.workloads.common.graphs.sampling import maven_observations
            actions = [op for op in path["ops"] if op["kind"] == "TOOL"]
            reasoning = [t["inference"]["reasoning_tokens"] for t in turns]
            totals.update(purpose=label, checks=score["checks"], artifact=digest, submitted=True,
                          registration_sha256=identity(settings), feedback_rules_sha256=settings.get("feedback_rules_sha256"),
                          replay_checked=False,
                          roles=dict(Counter(t["role"] for t in turns)), reasoning_zero=reasoning.count(0),
                          reasoning_missing=reasoning.count(None), input_digest=result["input_digest"],
                          max_decision_attempts=max(r["decision_attempt"] for r in entries if r["event"] == "reserve"),
                          zero_tool=not history, feedback=len(history)+2, contract_sha256=trace["contract"],
                          observations=maven_observations(actions))
        else:
            check(passed, "missing tool, submission or passing verification")
        verified += passed
        counts.append(len(history))
    check(len(counts) == width, "missing independent paths")
    cfg = trace["provider"]
    return dict(totals, tools=counts, multiline=multiline, failed_tools=failed, verified=verified, errors=errors,
                response_format=cfg["response_format"], format_sha256=cfg.get("format_sha256"), digest=trace["digest"])
