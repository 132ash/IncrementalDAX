"""Sample one graph on A or replay a frozen graph without any provider access."""
import argparse
import asyncio
import csv
from copy import deepcopy
import json
import os
from pathlib import Path

from evaluation.workloads.runner.engine import Engine, graph_id, validate
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.host import ready, target_for_arm
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.policy import (
    AGENT_CAPS, AGENT_TASKS, AGENT_WIDTHS, BRANCH_CAPS, BRANCH_WIDTHS, CAPS, EXPLORE_CAPS,
    EXPLORE_STRATEGIES, GRAPHS, recordable,
)
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.runner.vm.host_source import HANDOFF_MODES, check_handoff
from evaluation.workloads.inputs import NAMES, OFFLINE, ROLLOUT_GUEST, recorded_workload
from evaluation.workloads.common.sampling import flash
from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, TRACE, TRACE_ORIGINS, WIDTHS as ROLLOUT_WIDTHS

WIDTHS = {**AGENT_WIDTHS, **BRANCH_WIDTHS, **ROLLOUT_WIDTHS}
API_KEYS = ("EPCC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")


def read_graph(path):
    graph = json.loads(path.read_bytes())
    check("record_type" not in graph, "an upstream trajectory is not a replay graph")
    validate(graph)
    check(graph["input"] == recorded_workload(graph), "image or workload changed")
    return graph


def read_trajectory(path):
    """Check one immutable upstream log without compiling any replay operations."""
    data = path.read_bytes()
    raw = json.loads(data)
    check(raw.get("origin") in TRACE_ORIGINS and raw.get("record_type") == TRACE
          and raw.get("strategy") in ROLLOUT_WIDTHS and data == canonical(raw) + b"\n",
          "expected a canonical upstream trajectory")
    validate(raw)
    check(raw["input"] == recorded_workload(raw), "image or workload changed")
    return raw


def next_sample(base, label, *, codex=False):
    """Apply the registered order even when invoking sample directly."""
    from .main_report import cleanup_verified
    from evaluation.workloads.common.graphs.rollout_inventory import check_binding, check_registration

    expected = check_registration(base, codex=codex, flash=not codex, online=not codex)
    labels = [row["graph"] for row in expected]
    check(label in labels, "sample outside registered scope")
    done = labels[:labels.index(label)]
    upstream = base / "upstream"
    check({p.name for p in (upstream / "sample").glob("*")} == set(done),
          "sample out of order or prior attempt not archived")
    for name in done:
        folder = upstream / "sample" / name
        result = json.loads((folder / "result.json").read_bytes())
        previous = read_trajectory(folder / "trajectory.json")
        check_binding(previous, expected)
        check(result["status"] == "PASS" and result["variant"] == "A" and cleanup_verified(result)
              and previous["origin"] == ("codex-cli" if codex else flash.ORIGIN)
              and name == previous["task"] + "-" + previous["strategy"]
              and result["graph_id"] == previous["digest"]
              and (upstream / "costs" / (name + ".jsonl")).is_file(),
              "incomplete or live upstream sample")
    # An interrupted command may have changed the VM even if it returned
    # no feedback. Check dispatch events as well as completed operations.
    prior = list((upstream / "failed").glob(label + "-*"))
    ledger = upstream / "costs" / (label + ".jsonl")
    entries = [json.loads(s) for s in ledger.read_bytes().splitlines()] if ledger.exists() else []
    check(sum(e["event"] == ("start" if codex else "catalog") for e in entries) == len(prior),
          "missing failed attempt or sampling ledger")
    for attempt in prior:
        failed = json.loads((attempt / "result.json").read_bytes())
        feedback = attempt / "feedback.jsonl"
        journal = attempt / "dispatch.jsonl"
        check(not journal.exists() or not journal.stat().st_size, "cannot repeat a dispatched operation")
        check(failed["status"] == "FAIL" and failed["variant"] == "A" and cleanup_verified(failed)
              and (not feedback.exists() or not feedback.stat().st_size)
              and not (attempt / "trajectory.json").exists(), "cannot rerun an executed or live attempt")
        if failed["rollout_started"]:
            if (attempt / "partial.json").exists() or "scope" in expected[0]:
                check_binding(json.loads((attempt / "partial.json").read_bytes())["graph"], expected)
            events = json.loads((attempt / "failed-events.json").read_bytes())
            check(all(e["kind"] in ("START", "WAIT", "RETIRE") for e in events),
                  "cannot repeat a dispatched operation")
    if prior and not codex:
        check(not any(e["event"] == "receipt" for e in entries),
              "cannot resample a verified Flash decision")
        check(all(n < flash.MAX_ATTEMPTS for _, n in flash.dispatch_history(entries).values()),
              "Flash decision request limit reached")
    return expected


def approved_rollout(path, graph, *, engineering=False):
    """Bind a full graph or a derived solo path to the audited frozen batch."""
    from evaluation.workloads.common.graphs.rollout_inventory import approved

    check(not any(os.environ.get(key) for key in API_KEYS),
          "remove model credentials before replay")
    check(path.is_absolute() and path.resolve(strict=True) == path, "expected a local frozen graph")
    base = path.parent.parent
    paths = approved(base)
    if graph.get("source", graph).get("scope") in FORK_SCOPES:
        check(engineering and graph["strategy"] == "rollout-bpo", "engineering graph outside fork verification")
    check(graph.get("source", graph).get("origin") == flash.ORIGIN, "expected the current EPCC Flash batch")
    if graph.get("source", graph).get("schedule") in flash.FOUR_WAY:
        from evaluation.workloads.common.replay.cost import shared
        shared(graph)
    if graph["strategy"] == "rollout-single":
        # validate() has already regenerated the projection from this source.
        original = graph["source"]
        label = original["task"] + "-" + original["strategy"]
        source = base / "frozen" / (label + ".json")
        check(path == base / "solo" / (label + "-solo-" + graph["leaf"] + ".json")
              and source in paths and read_graph(source) == original, "foreign solo projection")
    else:
        check(path in paths and read_graph(path) == graph, "unapproved rollout")
    return paths


def first_tools(graph):
    """Keep the first save, its original fanout, and through each first tool."""
    if graph["task"] == "xarray":
        from evaluation.workloads.tasks.xarray.legacy import first_wave
        subset = first_wave(graph)
    else:
        check(graph["task"] == "ruff" and graph == read_graph(GRAPHS / "ruff-bpo.json"),
              "expected frozen Ruff BPO")
        subset = deepcopy(graph)
        subset["strategy"] = "bpo-first"
        subset["waves"] = subset["waves"][:2]
        parent, = subset["waves"][0]["paths"]
        child, = subset["waves"][1]["paths"]
        check(parent["save"] == child["parent"] == "trunk1" and child["id"] == "trunk2"
              and [op["kind"] for op in child["ops"][:2]] == ["WAIT", "TOOL"], "changed Ruff prefix")
        child.update(save=None, ops=child["ops"][:2])
        subset["waves"][1]["release"] = [parent["id"]]
        subset["digest"] = graph_id(subset)
    validate(subset)
    return subset


def _inventory(directory, caps, *, model=None):
    inventory = {}
    for label in caps:
        graph = read_graph(directory / f"{label}.json")
        check(graph["digests_only"] and label == graph["task"] + "-" + graph["strategy"],
              "unexpected graph identity")
        check(json.loads((directory / (graph["task"] + ".input.json")).read_bytes()) == graph["input"],
              "graph does not match the frozen input")
        if model is not None:
            check(graph["provider"]["model"] == model, "wrong model for " + label)
        inventory[label] = graph
    return inventory


def catalog(directory, caps=EXPLORE_CAPS, *, model=None):
    """Create a new manifest only after validating the complete exploration export."""
    inventory = _inventory(directory, caps, model=model)
    with (directory / "digests.csv").open("x", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["task", "strategy", "digest"])
        for graph in inventory.values():
            writer.writerow([graph["task"], graph["strategy"], graph["digest"]])


def check_inputs(directory=GRAPHS, caps=CAPS, *, model=None):
    """No root, registry, model or VM is required."""
    with (directory / "digests.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    published = {r["task"] + "-" + r["strategy"]: r["digest"] for r in rows}
    check(len(rows) == len(caps) and published.keys() == caps.keys(), "unexpected graph inventory")
    inventory = _inventory(directory, caps, model=model)
    for label, cap in caps.items():
        graph = inventory[label]
        check(graph["digest"] == published[label], "unpublished graph digest for " + label)
        print(label, graph["digest"], cap, "GiB")
    return inventory


def replay_profile(args, target):
    target = target_for_arm(target, args.arm)
    if target.get("idax_default"):
        check(args.handoff in (None, "indexed") and not args.clear_cache and not args.reclaim
              and not getattr(args, "audit_release", False)
              and not any(v for k, v in vars(args).items() if k.startswith("trace_")),
              "default IDAX replay requires indexed handoff without tracing or reclaim")
        args.handoff = "indexed"
    return target


async def execute(args, queue=None, *, sampling_key=None):
    if args.replay:
        from .backends import CLEAR_BUILD, SHARED_READ_BUILDS
        graph = read_graph(args.replay)
        check(graph["task"] == args.task, "different task")
        target = replay_profile(args, json.loads(args.target.read_bytes())) if args.target is not None else {}
        # The default C profile also serves ordinary application replays.
        # Every rollout still passes through inventory and trial admission below.
        if getattr(args, "clear_cache", False) or (not target.get("idax_default") and
                target.get("optimization_build") in (CLEAR_BUILD, *SHARED_READ_BUILDS)):
            check(graph["strategy"].startswith("rollout-"), "clear experiments require audited rollout inputs")
        if graph["strategy"] in EXPLORE_STRATEGIES and args.cap is None:
            args.cap = EXPLORE_CAPS[f"{args.task}-{graph['strategy']}"]
        if args.audit_release:
            check(graph["strategy"] == "bpo-release", "expected C4 release graph")
        if graph["strategy"].startswith("rollout-"):
            approved_rollout(args.replay, graph, engineering=args.arm == "S" and not args.clear_cache)
            if graph.get("schedule") in flash.FOUR_WAY:
                check(not any(v for k, v in vars(args).items() if k.startswith("trace_")),
                      "shared replay excludes diagnostic probes")
            check((target.get("replay_vcpus"), target.get("replay_guest_mib")) == ROLLOUT_GUEST,
                  "rollout replay requires 1x4096")
            if target["optimization_build"] in SHARED_READ_BUILDS:
                from evaluation.workloads.tasks.c4.shared_reads import authorize
                authorize(args, graph, target["optimization_build"])
            else:
                check(target["optimization_build"] == CLEAR_BUILD, "wrong rollout guest or build")
            check(target.get("guest_expedited") and target.get("ram_lower") == "buffered",
                  "wrong rollout guest or build")
            check(args.wait == "zero" and args.cap in (None, 12) and not args.reclaim
                  and ((args.arm == "S" and not args.handoff) or (args.arm == "C" and args.handoff == "indexed")),
                  "expected 12 GiB zero-wait S, S --clear-cache or C --handoff indexed")
            args.cap = 12
        elif graph["strategy"] in WIDTHS:
            check(args.wait == "zero", "agent graphs measure frozen tool execution with --wait zero")
            if args.cap is None:
                args.cap = {**AGENT_CAPS, **BRANCH_CAPS}[f"{args.task}-{graph['strategy']}"]
        elif args.task == "xarray":
            check(graph["strategy"] in ("bpo", "tvcache", "patr") and args.wait == "zero" and args.cap == 30.5,
                  "Xarray needs the frozen graph, zero wait and 30.5 GiB")
        if args.first_wave:
            check(graph["strategy"] == "bpo", "first wave requires BPO")
            check(args.wait == "zero" and args.cap == 30.5, "first wave requires zero wait and 30.5 GiB")
            graph = first_tools(graph)
    writers = args.trace_writers or args.trace_branches
    if writers:
        config = json.loads(args.target.read_bytes())
        check(config.get("optimization_build") == "opt19-next" and config.get("branching_zero"),
              "writer probe requires the opt19-next guest")
    content = args.trace_content or writers
    tracing = args.trace_layout or args.trace_sources or content
    online_rollout = not args.replay and args.sample in ROLLOUT_WIDTHS
    work, target, case = await ready(args.target, args.task, args.arm, version_trace=tracing,
                                     replay=bool(args.replay), rollout=online_rollout)
    switches = None
    if args.clear_cache:
        switches = {"clear_cache": "Y"}
    if args.handoff:
        mode, discard = HANDOFF_MODES[args.handoff]
        switches = dict(handoff_mode=mode, discard_handoff=discard)
        check_handoff(target, switches)
    if args.trace_fork:
        check("host_source" in target, "fork timing requires a host-source batch")
        case["trace_fork"] = True
    if args.trace_readers:
        check(target.get("host_source") == "off", "reader probe requires the disabled source policy")
    sampler = None
    if args.record:
        from evaluation.archive.workloads.record import collect
        graph = dict(schema=1, task=args.task, strategy=args.record, capacity=4, input=work,
                     origin="controlled", waves=[])
        sampler = collect
    if args.sample in WIDTHS:
        from evaluation.archive.workloads.agent import sampler as agent_sampler
        graph = dict(schema=1, task=args.task, strategy=args.sample, capacity=args.size,
                     input=work, origin=flash.ORIGIN if args.sample in ROLLOUT_WIDTHS else "epcc-tools", waves=[])
        if args.sample in ROLLOUT_WIDTHS and args.registration_digest:
            graph["registration_digest"] = args.registration_digest
            graph.update(protocol=args.protocol, native=args.native, shell_policy=args.shell_policy)
            if args.schedule:
                graph["schedule"] = args.schedule
            if args.scope in FORK_SCOPES:
                graph["scope"] = args.scope
        sampler = agent_sampler(graph, args.target.parent, model=args.model, queue=queue, sampling_key=sampling_key)
    elif args.sample:
        from evaluation.archive.workloads.search import Search, provider
        graph = dict(schema=1, task=args.task, strategy=args.sample, capacity=args.size,
                     input=work, waves=[])
        sampler = Search(provider(), args.task, args.sample, args.size)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)

    def factory(backend, _):
        trace = probe = None
        if args.audit_release:
            from .vm.c4_residency import ReleaseAudit
            probe = ReleaseAudit(args.arm)
        if args.trace_readers:
            from evaluation.checkpoint.files.readers import Readers
            from evaluation.checkpoint.files.run import diagnostic_module
            probe = Readers(args.task, diagnostic_module(target))
        if writers:
            from evaluation.checkpoint.writers import Writers
            probe = Writers(args.task, branches=args.trace_branches)
        if content:
            from evaluation.checkpoint.content import ContentTrace
            trace = ContentTrace(args.out / "source-trace")
        elif args.trace_layout:
            from evaluation.checkpoint.lifecycle import LayoutTrace
            trace = LayoutTrace(args.out / "source-trace")
        elif args.trace_sources:
            from .source_trace import SourceTrace
            trace = SourceTrace(args.out / "source-trace")
        return Engine(backend, args.out, graph, run=sampler, wait=args.wait, reclaim=args.reclaim,
                      source_trace=trace, probe=probe, switches=switches)

    result = await load_asb_runtime().run_case(
        case, work, dict(mode="campaign"), target, args.out.resolve(),
        engine_factory=factory, memory_cap_gib=args.cap)
    print(args.out, result["status"], result.get("error"), result.get("elapsed_ns"), flush=True)
    if result["status"] != "PASS":
        print(str(result.get("failure_diagnostics"))[-1200:])
        raise SystemExit(1)
    if args.replay:
        verify_events(graph, result)
        if args.audit_release:
            check(sum("release_restored" in e for e in result["events"]) == 1
                  and sum("release_cache" in e for e in result["events"])
                  == (graph["capacity"] if args.arm == "S" else 0), "missing C4 audit")
    check(result["service_cleanup"]["verified"], "unverified service cleanup")
    if "version_mode" in target:
        from .audit import check_version
        check_version(result, target["version_mode"], tracing, args.target.parent)
    if "host_source" in target:
        from .audit import check_policy, readbacks
        extra = None
        if args.trace_fork:
            timeline = args.out.resolve() / "fork-timeline.jsonl"
            extra = {"IDAX_FORK_TIMELINE": str(timeline)}
            windows = load_asb_runtime().prefault_readback(timeline, 131072)
            check(len(windows) == sum(e["kind"] == "FORK" for e in result["events"]), "missing restore spans")
        check_policy(result, args.arm, extra=extra)
        check(list(readbacks(result)), "missing guest readbacks")
    if args.trace_layout or content or "version_mode" in target or "host_source" in target:
        from .ram_verify import verify_run
        if graph["strategy"] not in ROLLOUT_WIDTHS or any(p["save"] for w in graph["waves"] for p in w["paths"]):
            verify_run(args.target.parent, args.out, result)
        else:
            check(not any(e["kind"] in ("SNAPSHOT", "FORK") for e in result["events"]), "unplanned save")
        if "version_mode" in target or "host_source" in target:
            from .audit import retire
            retire(args.target.parent, result)


def parse_args(argv=None):
    """Validate the CLI before acquiring a sampling lease or starting a run."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("task", choices=tuple(NAMES))
    parser.add_argument("out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", choices=("pilot", "bpo", "patr", "patr-long", "tvcache", *WIDTHS))
    mode.add_argument("--replay", type=Path)
    mode.add_argument("--record", choices=("bpo", "tvcache", "patr", "bpo-release", *EXPLORE_STRATEGIES))
    parser.add_argument("--size", type=int, choices=(2, 4, 8), default=4)
    parser.add_argument("--model", choices=("gpt-6.1-sol",))
    parser.add_argument("--arm", choices=tuple("ASMC"), default="A")
    parser.add_argument("--wait", choices=("recorded", "zero"), default="recorded")
    parser.add_argument("--reclaim", action="store_true")
    trace = parser.add_mutually_exclusive_group()
    trace.add_argument("--clear-cache", action="store_true", help="clear eligible guest file pages at each S checkpoint")
    trace.add_argument("--handoff", choices=tuple(HANDOFF_MODES),
                       help="C replay on buffered expedited wake, indexed, firstread, bulk, readahead, stream, demand or readaround. All indexed builds "
                            "support indexed, indexed-only and resident-discard")
    parser.add_argument("--audit-release", action="store_true",
                        help="diagnostic S/C only, verify C4 releases and census S before delivery")
    trace.add_argument("--trace-sources", action="store_true",
                       help="diagnostic C replay only, archive index metadata at wave boundaries")
    trace.add_argument("--trace-layout", action="store_true",
                       help="also read frozen ext4 metadata and inspect backing references")
    trace.add_argument("--trace-content", action="store_true",
                       help="layout plus private page fingerprints, perturbs cache and timing")
    trace.add_argument("--trace-writers", action="store_true",
                       help="content plus guest writer, writeback and reader events, diagnostic only")
    trace.add_argument("--trace-branches", action="store_true",
                       help="guest fingerprints at buffered writes and writeback, including unsaved branches")
    trace.add_argument("--trace-fork", action="store_true", help="host-source C diagnostic, trace restore stages")
    trace.add_argument("--trace-readers", action="store_true", help="sample sibling demand and PFNs at the Xarray barrier")
    parser.add_argument("--first-wave", action="store_true", help="Xarray or Ruff restore diagnostic through first tools")
    parser.add_argument("--cap", type=float)
    args = parser.parse_args(argv)
    if args.model and args.sample not in BRANCH_WIDTHS:
        parser.error("--model is restricted to multi-branch sampling")
    if args.clear_cache and (not args.replay or args.arm != "S" or args.reclaim):
        parser.error("clear-cache requires an S replay without host cache advice")
    if args.handoff and (not args.replay or args.arm != "C" or args.reclaim):
        parser.error("handoff variants require a C replay without cache advice")
    if args.audit_release and (not args.replay or args.task != "c4" or args.arm not in ("S", "C")
                               or args.reclaim or any(v for k, v in vars(args).items() if k.startswith("trace_"))):
        parser.error("release audit requires a standalone C4 S/C replay")
    if args.sample in WIDTHS:
        if args.task not in AGENT_TASKS or (args.size != WIDTHS[args.sample]
                and not (args.sample in ROLLOUT_WIDTHS and args.size == 4)):
            parser.error("expected an agent workload with policy width 8, 4 or 2")
    elif args.sample and args.task not in ("django", "ruff"):
        parser.error("online sampling requires Django or Ruff")
    if args.record and (args.task not in OFFLINE or args.arm != "A" or args.reclaim):
        parser.error("controlled recording requires an offline task on A")
    if args.record and not recordable(args.task, args.record):
        parser.error("unsupported task for this recording policy")
    if args.first_wave and (args.task not in ("xarray", "ruff") or not (args.trace_fork or args.trace_readers)):
        parser.error("--first-wave requires Xarray or Ruff --trace-fork or Xarray --trace-readers")
    if args.trace_readers and (args.task != "xarray" or not args.first_wave):
        parser.error("--trace-readers requires Xarray --first-wave")
    if (args.trace_sources or args.trace_layout or args.trace_content or args.trace_writers
            or args.trace_branches or args.trace_fork or args.trace_readers) and (
            args.arm != "C" or args.reclaim or args.sample):
        parser.error("source tracing requires a C replay without cache advice")
    if args.sample == "patr-long" and (args.task != "ruff" or args.size != 4):
        parser.error("patr-long requires ruff and size 4")
    if args.sample and args.arm != "A" or args.reclaim and args.arm in "AS":
        parser.error("sample on A, reclaim only on incremental DAX")
    return args


if __name__ == "__main__":
    args = parse_args()
    if args.sample:
        from evaluation.workloads.common.sampling.request_queue import RequestQueue, sampling_lease

        with sampling_lease() as state:
            queue = sampling_key = None
            if args.sample in ROLLOUT_WIDTHS:
                sampling_key = os.environ.pop("EPCC_API_KEY", "").strip()
                check(sampling_key and not any(c.isspace() for c in sampling_key), "missing EPCC credential")
                base = args.target.parent.parent
                label = args.task + "-" + args.sample
                check(base.is_absolute() and base == base.resolve(strict=True)
                      and args.target == base / "upstream/target.json" and not (base / "frozen").exists()
                      and args.out == base / "upstream/sample" / label and not args.out.exists(),
                      "wrong or already completed sampling batch")
                check(not any(os.environ.get(k) for k in API_KEYS),
                      "unexpected non-EPCC credentials")
                from .events import identity
                expected = next_sample(base, label)
                if args.size != next(row["capacity"] for row in expected if row["graph"] == label):
                    raise SystemExit("sampling capacity differs from registration")
                args.registration_digest = identity(expected)
                args.protocol = expected[0]["protocol"]
                args.schedule = expected[0].get("schedule")
                args.scope = expected[0].get("scope")
                args.shell_policy = expected[0].get("shell_policy")
                args.native = expected[0]["response_format"] == "tool_calls"
                flash.verify_probe(base, native=args.native)
                queue = RequestQueue(state)
            asyncio.run(execute(args, queue, sampling_key=sampling_key))
    else:
        asyncio.run(execute(args))
