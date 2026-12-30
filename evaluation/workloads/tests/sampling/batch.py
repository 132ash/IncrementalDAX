"""Build synthetic batch receipts using the production rollout scheduler."""
import json

from evaluation.archive.workloads import codex_provider as cli
from evaluation.archive.workloads.codex_ledger import CodexProvider
from evaluation.workloads.common.graphs import sampling
from evaluation.workloads.common.graphs.rollout_inventory import check_registration
from evaluation.workloads.common.sampling import flash, provenance
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, Rollout
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.inputs import workload
from evaluation.workloads.tests.fixtures import Engine, clean_service


def codex_client(base, label, *, denied=False, first_tools=False):
    folder = base / "cli" / label
    folder.mkdir(parents=True)
    probe = label == "probe"
    if probe:
        (base / "cli/login.sha256").write_text(identity("fixture") + "\n")

    def answer(query, name, index):
        last = json.dumps(dict(action="inspect", command="pwd") if probe else dict(action="submit", command=None))
        if first_tools and name in ("g0p0-1", "g0p1-1"):
            last = json.dumps(dict(action="inspect", command="ls"))
        stream = [dict(type="thread.started", thread_id=label + name), dict(type="turn.started"),
                  dict(type="item.completed", item=dict(type="agent_message", text=last)),
                  dict(type="turn.completed", usage=dict(input_tokens=16, cached_input_tokens=8, output_tokens=4))]
        receipt = dict(login=identity("fixture"), config=cli.provider_config(), graph=label, index=index,
                       request_id=name, prompt_sha256=identity(query), stderr="", last=last, exit_code=0,
                       stdout="".join(json.dumps(e) + "\n" for e in stream))
        if denied:
            receipt.update(stdout="", exit_code=1, last="", stderr="quota exhausted")
        (folder / f"{index}.json").write_bytes(canonical(receipt) + b"\n")
        return cli.parse(receipt)

    ledger = base / ("cli" if probe else "upstream/costs") / (label + ".jsonl")
    return CodexProvider(ledger, label, cfg=cli.provider_config(), queue=RequestQueue(base / "queue"), invoke=answer)


async def submit_batch(base, entry, *, first_tools=False, epcc=False):
    label = entry["graph"]
    native = entry.get("response_format") == "tool_calls"
    folder = base / "upstream/sample" / label
    folder.mkdir(parents=True)
    if epcc:
        client = flash.client(base / "upstream/costs" / (label + ".jsonl"), label,
                              RequestQueue(base / "queue"), key="fixture-secret", scope=entry.get("scope"),
                              native=native)
    else:
        client = codex_client(base, label, first_tools=first_tools)
    engine = Engine(entry["strategy"], task=entry["task"])
    raw = engine.graph
    cpu, mib = entry["vcpu"], entry["memory_mib"]
    raw["input"] = workload(entry["task"], vcpu=cpu, memory_mib=mib)
    raw.update(origin=flash.ORIGIN if epcc else "codex-cli")
    if "batch_id" in entry:
        raw.update(registration_digest=identity(check_registration(base)), shell_policy=entry["shell_policy"])
    if entry.get("scope") in FORK_SCOPES:
        raw["scope"] = entry["scope"]
    if "protocol" in entry:
        raw["protocol"] = entry["protocol"]
    if "schedule" in entry:
        raw["schedule"] = entry["schedule"]
    if native:
        raw["native"] = True
    await Rollout(raw, client)(engine)
    for path in sampling.segments(raw):
        if path["save"]:
            continue
        artifact = next(op for op in path["ops"] if op["kind"] == "ARTIFACT")
        artifact["feedback"]["stdout"] = "ABSENT\n"
        artifact["expected"] = identity(artifact["feedback"])
    raw["digest"] = graph_id(raw)
    result = dict(status="PASS", variant="A", backend="agentenv-upstream", build_id=provenance.rollout.BUILDS["A"],
                  graph_id=raw["digest"], wait="recorded", input_digest=raw["input"]["input_digest"],
                  image=raw["input"]["spec"]["image"], fair=True, effective=dict(allow_internet_access=False),
                  memory_mib=mib, prepared_cache_verified=True, image_cache_reused=True, guest_cache_policy="natural",
                  service_cleanup=clean_service(), elapsed_ns=1000,
                  evidence=dict(vms=[dict(vcpu=cpu, memory_mib=mib) for _ in raw["turns"]]))
    for name, data in (("trajectory", raw), ("result", result), ("request", dict(workload=raw["input"]))):
        (folder / (name + ".json")).write_bytes(canonical(data) + b"\n")
