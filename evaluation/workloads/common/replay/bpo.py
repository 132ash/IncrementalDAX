"""One engineering comparison, scoped to a reviewed four-way BPO."""
from hashlib import sha256
import json
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.setup.experiment.readiness import backing, validate_ready
from evaluation.workloads.common.graphs.rollout_inventory import BPO_SCOPES, approved_inventory, edited_tool
from evaluation.workloads.common.sampling.flash import DESIGNED
from evaluation.workloads.runner.backends import BATCHED_REPORT_BUILD
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.tasks.cython import functions
from evaluation.workloads.tasks.pdf import formatter, loopback, pending

BUILD_ID = "946901b455de050e98399fcf587c08146027c2a4ce3b2cdca3e46f7345d26930"
ORDER = "SDI"


def frozen(base, task):
    # For C4 validate the original full inventory before selecting its BPO.
    # Single-graph registrations have a separate scope, never a truncated triplet.
    scope = task if task == "c4" else task + "-bpo"
    check(scope == "c4" or scope in BPO_SCOPES, "unknown BPO comparison")
    sources = approved_inventory(base)
    path = base / "frozen" / (task + "-rollout-bpo.json")
    check(path in sources and len(sources) == (3 if task == "c4" else 1), "wrong BPO inventory")
    graph = sources[path]
    check(graph["schedule"] == DESIGNED and graph["strategy"] == "rollout-bpo"
          and graph["task"] == task and len(graph["waves"][-1]["paths"]) == 4
          and graph["input"]["spec"]["vcpu"] == 1 and graph["input"]["spec"]["memory_mib"] == 4096,
          "expected a reviewed four-way BPO")
    return path, graph


def registration(base, graph):
    record = dict(task=graph["task"], digest=graph["digest"], registration=graph["registration_digest"],
                  order=ORDER, build=BUILD_ID, cap_gib=12, wait="zero")
    if functions.applies(graph):
        record.update(reader=functions.READER, references=functions.load(base, graph)["digest"],
                      full_stdout_bytes=functions.FULL)
    if "tool_edit" in graph:
        edit = graph["tool_edit"]
        record["edit"] = dict(source=edit["source"], branch=edit["branch"], tool=edit["tool"],
                              before=identity(edit["original"]), after=identity(edited_tool(graph)))
    return record


def select(base, task):
    path, graph = frozen(base, task)
    return path, registration(base, graph)


def register_readers(base, record):
    if record["digest"] == functions.REVISED:
        with (base / "test-summary.json").open("xb") as stream:
            stream.write(functions.receipt())
    if record["digest"] == loopback.GRAPH:
        with (base / "guest-bootstrap.json").open("xb") as stream:
            stream.write(loopback.receipt())
        with (base / "formatter.json").open("xb") as stream:
            stream.write(formatter.receipt())
        with (base / "pending.json").open("xb") as stream:
            stream.write(pending.receipt())


def check_readers(base, graph):
    if graph["digest"] == functions.REVISED:
        check((base / "test-summary.json").read_bytes() == functions.receipt(), "different pytest log reader")
    if loopback.applies(graph):
        check((base / "guest-bootstrap.json").read_bytes() == loopback.receipt()
              and (base / "formatter.json").read_bytes() == formatter.receipt()
              and (base / "pending.json").read_bytes() == pending.receipt(), "different PDF replay settings")


def locked(base, *, register=False):
    path = base / "bpo.json"
    manifest = json.loads((base / "manifest.json").read_bytes())
    check(build_identity(manifest) == manifest["build_id"] == BUILD_ID
          and manifest["standard_kvm"]["build"] == BATCHED_REPORT_BUILD, "different BPO build")
    if register:
        from evaluation.workloads.common.contracts import private_input
        private_input(base, register)
        source, record = select(base, register)
        register_readers(base, record)
        with path.open("xb") as stream:
            stream.write(canonical(record) + b"\n")
    else:
        raw = path.read_bytes()
        source, record = select(base, json.loads(raw)["task"])
        check(raw == canonical(record) + b"\n", "different BPO registration")
    return source


def check_release(folder):
    """Bind a completed cell to its audited result and the shared image, including the last I."""
    batch = folder.parents[2]
    marker = batch / "runtime-released.json"
    check(marker.is_file() and not marker.is_symlink(), "previous BPO cell not audited and released")
    data = (folder / "result.json").read_bytes()
    result = json.loads(data)
    run = Path(result["runtime"])
    proof = dict(result_sha256=sha256(data).hexdigest(), backing=identity(backing(folder)[2]))
    check(result["status"] == "PASS" and result["batch"] == batch.name
          and run.parent == batch / "runtime" / result["backend"] and not run.exists()
          and marker.read_bytes() == canonical(proof) + b"\n", "invalid BPO release receipt")


def authorize(args, graph):
    """Independent of the legacy shared-reads I-only trial and clear triplets."""
    base = args.replay.parents[1]
    source = locked(base)
    check_readers(base, graph)
    variant = "I" if args.arm == "C" else "D" if args.clear_cache else "S"
    batch = base / f"{source.stem}-r1-{variant}"
    check(args.replay == source and args.target == batch / "target.json"
          and args.out == batch / "replay" / source.stem / args.arm and not args.out.exists()
          and args.cap == 12 and not args.audit_release and graph == read_graph(source),
          "wrong BPO comparison cell")
    for previous in ORDER[:ORDER.index(variant)]:
        prior = base / f"{source.stem}-r1-{previous}"
        check_release(prior / "replay" / source.stem / "S")
    validate_ready(batch, json.loads((base / "manifest.json").read_bytes()), [(source.stem, args.arm)], 20)
