"""Sample one graph on A or replay a frozen graph without any provider access."""
import argparse
import asyncio
from copy import deepcopy
import json
from pathlib import Path

from evaluation.workloads.runner.engine import Engine, graph_id, validate
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.inputs import workload


def read_graph(path):
    graph = json.loads(path.read_bytes())
    validate(graph)
    check(graph["input"] == workload(graph["task"]), "image or workload changed")
    return graph


def first_tools(graph):
    """Keep the first save, its original fanout, and through each first tool."""
    if graph["task"] == "xarray":
        from evaluation.workloads.xarray import first_wave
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


def check_inputs():
    """No root, registry, model or VM is required."""
    for label, cap in CAPS.items():
        graph = read_graph(GRAPHS / f"{label}.json")
        check(graph["digests_only"] and label == graph["task"] + "-" + graph["strategy"],
              "unexpected graph identity")
        check(json.loads((GRAPHS / (graph["task"] + ".input.json")).read_bytes()) == graph["input"],
              "graph does not match the frozen input")
        print(label, graph["digest"], cap, "GiB")


async def execute(args):
    if args.replay:
        graph = read_graph(args.replay)
        check(graph["task"] == args.task, "different task")
        if args.task == "xarray":
            check(graph["strategy"] == "bpo" and args.wait == "zero" and args.cap == 30.5,
                  "Xarray needs the frozen graph, zero wait and 30.5 GiB")
        if args.first_wave:
            check(args.wait == "zero" and args.cap == 30.5, "first wave requires zero wait and 30.5 GiB")
            graph = first_tools(graph)
    writers = args.trace_writers or args.trace_branches
    if writers:
        config = json.loads(args.target.read_bytes())
        check(config.get("optimization_build") == "opt19-next" and config.get("branching_zero"),
              "writer probe requires the opt19-next guest")
    content = args.trace_content or writers
    tracing = args.trace_layout or args.trace_sources or content
    work, target, case = await ready(args.target, args.task, args.arm, version_trace=tracing)
    if args.trace_fork:
        check("host_source" in target, "fork timing requires a host-source batch")
        case["trace_fork"] = True
    if args.trace_readers:
        check(target.get("host_source") == "off", "reader probe requires the disabled source policy")
    sampler = None
    if args.sample:
        from evaluation.workloads.search import Search, provider
        graph = dict(schema=1, task=args.task, strategy=args.sample, capacity=args.size,
                     input=work, waves=[])
        sampler = Search(provider(), args.task, args.sample, args.size)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)

    def factory(backend, _):
        trace = probe = None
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
                      source_trace=trace, probe=probe)

    result = await load_asb_runtime().run_case(
        case, work, dict(mode="campaign"), target, args.out.resolve(),
        engine_factory=factory, memory_cap_gib=args.cap)
    print(args.out, result["status"], result.get("error"), result.get("elapsed_ns"), flush=True)
    if result["status"] != "PASS":
        print(str(result.get("failure_diagnostics"))[-1200:])
        raise SystemExit(1)
    if args.replay:
        verify_events(graph, result)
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
        check_policy(result, "C", extra=extra)
        check(list(readbacks(result)), "missing C readbacks")
    if args.trace_layout or content or "version_mode" in target or "host_source" in target:
        from .ram_verify import verify_run
        verify_run(args.target.parent, args.out, result)
        if "version_mode" in target or "host_source" in target:
            from .audit import retire
            retire(args.target.parent, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("task", choices=("django", "ruff", "xarray"))
    parser.add_argument("out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", choices=("pilot", "bpo", "patr", "patr-long", "tvcache"))
    mode.add_argument("--replay", type=Path)
    parser.add_argument("--size", type=int, choices=(2, 4, 8), default=4)
    parser.add_argument("--arm", choices=tuple("ASMC"), default="A")
    parser.add_argument("--wait", choices=("recorded", "zero"), default="recorded")
    parser.add_argument("--reclaim", action="store_true")
    trace = parser.add_mutually_exclusive_group()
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
    args = parser.parse_args()
    if args.task == "xarray" and args.sample:
        parser.error("Xarray is a frozen replay only")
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
    asyncio.run(execute(args))
