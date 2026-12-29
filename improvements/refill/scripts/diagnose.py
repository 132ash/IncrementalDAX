"""Replay the frozen Log4j2 sessions with file events, outside cost measurement."""
import argparse
import asyncio
from pathlib import Path

from evaluation.checkpoint.files.run import diagnostic_module
from evaluation.workloads.runner.audit import check_policy, readbacks, retire
from evaluation.workloads.runner.engine import Engine
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.host import ready, repeat
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.policy import SMOKE
from evaluation.workloads.runner.ram_verify import verify_run
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.runtime import load_asb_runtime
from .probe import Probe
from .during import During


async def diagnose(seed, batch, arm, during):
    await replay(seed, batch, arm, SMOKE, During if during else Probe)


async def replay(seed, batch, arm, source, observer, switches=None):
    graph = read_graph(source)
    repeat(seed, batch)
    work, target, case = await ready(batch / "target.json", graph["task"], arm, replay=True)
    out = batch / "replay" / source.stem / arm
    out.mkdir(mode=0o700, parents=True)

    def factory(backend, _):
        probe = observer(graph["task"], arm, diagnostic_module(target))
        return Engine(backend, out, graph, wait="zero", probe=probe, switches=switches)

    result = await load_asb_runtime().run_case(
        case, work, dict(mode="campaign"), target, out.resolve(),
        engine_factory=factory, memory_cap_gib=12)
    check(result["status"] == "PASS", str(result.get("error")))
    check(result["service_cleanup"]["verified"], "unverified service cleanup")
    verify_events(graph, result)
    check_policy(result, arm)
    if any(p["save"] for w in graph["waves"] for p in w["paths"]):
        check(list(readbacks(result)), "missing guest readbacks")
        verify_run(batch, out, result)
    else:
        check(not any(e["kind"] in ("SNAPSHOT", "FORK") for e in result["events"]),
              "unexpected snapshot on a forest of independent roots")
    retire(batch, result)
    print(out, result["status"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("batch", type=Path)
    parser.add_argument("arm", choices=("S", "M"))
    parser.add_argument("--during", action="store_true")
    args = parser.parse_args()
    asyncio.run(diagnose(args.seed, args.batch, args.arm, args.during))
