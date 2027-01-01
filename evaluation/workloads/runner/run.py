"""Sample one graph on A or replay a frozen graph without any provider access."""
import argparse
import asyncio
import json
import os
from pathlib import Path

from evaluation.workloads.runner.engine import Engine, validate
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.host import ready, target_for_arm
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.policy import asi_cap
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.runner.vm.host_source import HANDOFF_MODES, check_handoff
from evaluation.workloads.inputs import NAMES, ROLLOUT_GUEST, recorded_workload
from evaluation.workloads.common.sampling import flash
from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, TRACE, TRACE_ORIGINS, WIDTHS as ROLLOUT_WIDTHS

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


def replay_profile(args, target):
    target = target_for_arm(target, args.arm)
    check("version_mode" not in target, "unsupported replay target")
    if target.get("idax_default"):
        check(args.handoff in (None, "indexed") and not args.clear_cache and not args.reclaim
              and not getattr(args, "audit_release", False) and not getattr(args, "first_wave", False)
              and not any(v for k, v in vars(args).items() if k.startswith("trace_")),
              "default IDAX replay requires indexed handoff without tracing or reclaim")
        args.handoff = "indexed"
    return target


def authorize_asi(args, graph, target):
    """The three-system registration admits only complete, uninstrumented replays."""
    from .backends import BATCHED_REPORT_BUILD
    from evaluation.workloads.common.replay.asi import authorize

    check(graph.get("schedule") == flash.DESIGNED and graph["capacity"] == len(graph["waves"][-1]["paths"]) == 4,
          "expected a four-way rollout graph")
    cap = asi_cap(args.target.parent.parent, args.arm)
    check(args.arm in ("A", "S", "C") and args.handoff == ("indexed" if args.arm == "C" else None)
          and args.wait == "zero" and args.cap in (None, cap) and not args.clear_cache and not args.reclaim
          and not getattr(args, "audit_release", False) and not getattr(args, "first_wave", False)
              and not any(v for k, v in vars(args).items() if k.startswith("trace_")),
          "expected registered budget and zero-wait A, S or C --handoff indexed without clearing or probes")
    if args.arm == "A":
        check(target.get("optimization_build", "opt19-next") == "opt19-next"
              and not {"host_source", "standard_prefault", "ram_lower", "guest_expedited"} & target.keys(),
              "expected upstream AgentENV target")
    else:
        check(target.get("optimization_build") == BATCHED_REPORT_BUILD
              and target.get("guest_expedited") is True and target.get("ram_lower") == "buffered",
              "wrong BPO comparison build or guest")
    args.cap = cap
    authorize(args, graph)


async def execute(args, queue=None, *, sampling_key=None):
    if args.replay:
        from .backends import CLEAR_BUILD
        graph = read_graph(args.replay)
        check(graph["task"] == args.task, "different task")
        target = replay_profile(args, json.loads(args.target.read_bytes())) if args.target is not None else {}
        asi = args.target is not None and (args.target.parent.parent / "asi.json").is_file()
        if asi:
            check(graph["strategy"] in ("rollout-bpo", "rollout-patr", "rollout-tvcache"),
                  "ASI batches require the registered BPO or follow-up graph")
        check(graph["strategy"].startswith("rollout-"), "expected a rollout graph")
        inventory = approved_rollout(args.replay, graph, engineering=args.arm == "S" and not args.clear_cache)
        if graph.get("schedule") in flash.FOUR_WAY:
            check(not any(v for k, v in vars(args).items() if k.startswith("trace_")),
                  "shared replay excludes diagnostic probes")
        check((target.get("replay_vcpus"), target.get("replay_guest_mib")) == ROLLOUT_GUEST,
              "rollout replay requires 1x4096")
        if asi:
            authorize_asi(args, graph, target)
        else:
            # Fresh BPO graphs have no scope. The audited inventory distinguishes
            # single-graph screening from the original three-graph C4 batch.
            screening = graph.get("schedule") == flash.DESIGNED and len(inventory) == 1
            if screening or (args.replay.parents[1] / "bpo.json").exists():
                from .backends import BATCHED_REPORT_BUILD
                from evaluation.workloads.common.replay.bpo import authorize
                check(target["optimization_build"] == BATCHED_REPORT_BUILD, "wrong BPO comparison build")
                authorize(args, graph)
            else:
                check(target["optimization_build"] == CLEAR_BUILD, "wrong rollout guest or build")
            check(target.get("guest_expedited") and target.get("ram_lower") == "buffered",
                  "wrong rollout guest or build")
            check(args.wait == "zero" and args.cap in (None, 12) and not args.reclaim
                  and ((args.arm == "S" and not args.handoff) or (args.arm == "C" and args.handoff == "indexed")),
                  "expected 12 GiB zero-wait S, S --clear-cache or C --handoff indexed")
            args.cap = 12
    online_rollout = not args.replay and args.sample in ROLLOUT_WIDTHS
    work, target, case = await ready(args.target, args.task, args.arm, version_trace=False,
                                     replay=bool(args.replay), rollout=online_rollout)
    upstream_replay = args.replay and args.arm == "A"
    if upstream_replay:
        from .backends import UPSTREAM
        from .evidence import BUILDS
        check(target["backend"] == UPSTREAM and target["build_id"] == BUILDS["A"],
              "different upstream AgentENV build")
    switches = None
    if args.clear_cache:
        switches = {"clear_cache": "Y"}
    if args.handoff:
        mode, discard = HANDOFF_MODES[args.handoff]
        switches = dict(handoff_mode=mode, discard_handoff=discard)
        check_handoff(target, switches)
    sampler = None
    if args.sample:
        from evaluation.workloads.common.sampling.rollout import sampler as rollout_sampler
        graph = dict(schema=1, task=args.task, strategy=args.sample, capacity=args.size,
                     input=work, origin=flash.ORIGIN, waves=[])
        if args.registration_digest:
            graph["registration_digest"] = args.registration_digest
            graph.update(protocol=args.protocol, native=args.native, shell_policy=args.shell_policy)
            if args.schedule:
                graph["schedule"] = args.schedule
            from evaluation.workloads.common.sampling.derived import SCOPES
            if args.scope in (*FORK_SCOPES, *SCOPES):
                graph["scope"] = args.scope
            if getattr(args, "continued_from", None):
                graph["continued_from"] = args.continued_from
        sampler = rollout_sampler(graph, args.target.parent, queue, sampling_key)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)

    def factory(backend, _):
        return Engine(backend, args.out, graph, run=sampler, wait=args.wait, reclaim=args.reclaim,
                      switches=switches)

    result = await load_asb_runtime().run_case(
        case, work, dict(mode="campaign"), target, args.out.resolve(),
        engine_factory=factory, memory_cap_gib=args.cap)
    print(args.out, result["status"], result.get("error"), result.get("elapsed_ns"), flush=True)
    if result["status"] != "PASS":
        print(str(result.get("failure_diagnostics"))[-1200:])
        raise SystemExit(1)
    if args.replay:
        verify_events(graph, result)
        if upstream_replay:
            from .audit import check_upstream_bpo
            check_upstream_bpo(result)
    check(result["service_cleanup"]["verified"], "unverified service cleanup")
    if "host_source" in target:
        from .audit import check_policy, readbacks, retire
        from .ram_verify import verify_run

        check_policy(result, args.arm)
        check(list(readbacks(result)), "missing guest readbacks")
        if any(p["save"] for w in graph["waves"] for p in w["paths"]):
            verify_run(args.target.parent, args.out, result)
        else:
            check(not any(e["kind"] in ("SNAPSHOT", "FORK") for e in result["events"]), "unplanned save")
        retire(args.target.parent, result)


def parse_args(argv=None):
    """Validate the CLI before acquiring a sampling lease or starting a run."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("task", choices=tuple(NAMES))
    parser.add_argument("out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", choices=tuple(ROLLOUT_WIDTHS))
    mode.add_argument("--replay", type=Path)
    parser.add_argument("--size", type=int, choices=(2, 4, 8), default=4)
    parser.add_argument("--arm", choices=tuple("ASC"), default="A")
    parser.add_argument("--wait", choices=("recorded", "zero"), default="recorded")
    parser.add_argument("--reclaim", action="store_true")
    trace = parser.add_mutually_exclusive_group()
    trace.add_argument("--clear-cache", action="store_true", help="clear eligible guest file pages at each S checkpoint")
    trace.add_argument("--handoff", choices=tuple(HANDOFF_MODES),
                       help="C replay on buffered expedited wake, indexed, firstread, bulk, readahead, stream, demand or readaround. All indexed builds "
                            "support indexed, indexed-only and resident-discard")
    parser.add_argument("--cap", type=float)
    args = parser.parse_args(argv)
    if args.clear_cache and (not args.replay or args.arm != "S" or args.reclaim):
        parser.error("clear-cache requires an S replay without host cache advice")
    if args.handoff and (not args.replay or args.arm != "C" or args.reclaim):
        parser.error("handoff variants require a C replay without cache advice")
    if args.sample and args.size not in (4, ROLLOUT_WIDTHS[args.sample]):
        parser.error("expected the registered rollout width")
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
                args.continued_from = expected[0].get("continued_from")
                check(not args.continued_from or args.sample != "rollout-bpo", "cannot resample a continuation anchor")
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
