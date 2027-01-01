"""Build synthetic batch receipts using the production rollout scheduler."""

from evaluation.workloads.common.graphs.rollout_inventory import check_registration
from evaluation.workloads.common.sampling import flash, provenance
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, Rollout
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.inputs import workload
from evaluation.workloads.tests.fixtures import Engine, clean_service


async def submit_batch(base, entry, *, first_tools=False, epcc=True):
    label = entry["graph"]
    native = entry.get("response_format") == "tool_calls"
    folder = base / "upstream/sample" / label
    folder.mkdir(parents=True)
    client = flash.client(base / "upstream/costs" / (label + ".jsonl"), label,
                          RequestQueue(base / "queue"), key="fixture-secret", scope=entry.get("scope"),
                          native=native)
    engine = Engine(entry["strategy"], task=entry["task"])
    engine.out = folder
    raw = engine.graph
    raw["capacity"] = entry["capacity"]
    cpu, mib = entry["vcpu"], entry["memory_mib"]
    raw["input"] = workload(entry["task"], vcpu=cpu, memory_mib=mib)
    raw.update(origin=flash.ORIGIN)
    if "batch_id" in entry:
        raw.update(registration_digest=identity(check_registration(base)), shell_policy=entry["shell_policy"])
    from evaluation.workloads.common.sampling.derived import SCOPES
    if entry.get("scope") in (*FORK_SCOPES, *SCOPES):
        raw["scope"] = entry["scope"]
    if "continued_from" in entry:
        raw["continued_from"] = entry["continued_from"]
    if "protocol" in entry:
        raw["protocol"] = entry["protocol"]
    if "schedule" in entry:
        raw["schedule"] = entry["schedule"]
    if native:
        raw["native"] = True
    await Rollout(raw, client)(engine)
    raw["digest"] = graph_id(raw)
    result = dict(status="PASS", variant="A", backend="agentenv-upstream", build_id=provenance.rollout.BUILDS["A"],
                  graph_id=raw["digest"], wait="recorded", input_digest=raw["input"]["input_digest"],
                  image=raw["input"]["spec"]["image"], fair=True, effective=dict(allow_internet_access=False),
                  memory_mib=mib, prepared_cache_verified=True, image_cache_reused=True, guest_cache_policy="natural",
                  service_cleanup=clean_service(), elapsed_ns=1000,
                  evidence=dict(vms=[dict(vcpu=cpu, memory_mib=mib) for _ in raw["turns"]]))
    for name, data in (("trajectory", raw), ("result", result), ("request", dict(workload=raw["input"]))):
        (folder / (name + ".json")).write_bytes(canonical(data) + b"\n")
