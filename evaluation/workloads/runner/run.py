"""Sample one graph on A or replay a frozen graph without any provider access."""
import argparse
import asyncio
import json
from pathlib import Path

from evaluation.workloads.runner.engine import Engine, validate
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
    work, target, case = await ready(args.target, args.task, args.arm)
    sampler = None
    if args.sample:
        from evaluation.workloads.search import Search, provider
        graph = dict(schema=1, task=args.task, strategy=args.sample, capacity=args.size,
                     input=work, waves=[])
        sampler = Search(provider(), args.task, args.sample, args.size)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)

    def factory(backend, _):
        return Engine(backend, args.out, graph, run=sampler, wait=args.wait, reclaim=args.reclaim)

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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("task", choices=("django", "ruff"))
    parser.add_argument("out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", choices=("pilot", "bpo", "patr", "tvcache"))
    mode.add_argument("--replay", type=Path)
    parser.add_argument("--size", type=int, choices=(2, 4, 8), default=4)
    parser.add_argument("--arm", choices=tuple("ASMC"), default="A")
    parser.add_argument("--wait", choices=("recorded", "zero"), default="recorded")
    parser.add_argument("--reclaim", action="store_true")
    parser.add_argument("--cap", type=float)
    args = parser.parse_args()
    if args.sample and args.arm != "A" or args.reclaim and args.arm in "AS":
        parser.error("sample on A, reclaim only on incremental DAX")
    asyncio.run(execute(args))
