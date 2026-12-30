"""Execute the controlled Maven TVCache paths on A and export only audited receipts."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket

from evaluation.workloads.tasks.maven import deep, maven_prefix
from evaluation.workloads.isolation import require_offline
from evaluation.workloads.common.sampling.flash import MAVEN_SCHEDULE
from evaluation.workloads.isolation import isolate_service
from evaluation.workloads.common.sampling.request_queue import sampling_lease
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.runner.engine import Engine, validate
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.inputs import guest_size
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.run import API_KEYS, read_graph
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.common.sampling.provenance import physical_paths
from evaluation.workloads.common.sampling.provenance import clean, read, rollout
from evaluation.workloads.common.sampling.collect import RUN, isolated
from evaluation.workloads.common.sampling.release import release_cases

LABEL = "prefix-check"
NAMES = tuple(f"t{i}" for i in range(8))


def original(base):
    tv, _, _ = approved(base, scope="maven")
    source = read_graph(tv)
    check(source["strategy"] == "rollout-tvcache" and source.get("schedule") == MAVEN_SCHEDULE
          and "control" not in source, "expected the original three frozen Maven graphs")
    return source


async def execute(engine, source, commands):
    """Recreate each path from a fresh root, stopping the wave at the first mismatch."""
    async def solve(path):
        steps = commands[path.name]
        kinds = ["TOOL"] * (len(steps) - 2) + ["ARTIFACT", "VERIFY"]
        for index, (command, kind) in enumerate(zip(steps, kinds, strict=True)):
            await path.exec(command, kind)
            try:
                maven_prefix.check_step(source, path.name, index, path.path["ops"][-1]["feedback"],
                                        engine.graph["source_clocks"], engine.graph["origin"])
            except ValueError as error:
                event = next(row for row in reversed(engine.rows)
                             if row["branch_id"] == path.name and row.get("index") == index)
                try:
                    with (engine.out / "first-divergence.json").open("xb") as out:
                        out.write(canonical(dict(event=event["event_id"], name=path.name, index=index,
                                                 reason=str(error), actual=event["feedback_id"])) + b"\n")
                except FileExistsError:
                    pass
                raise

    for names in (NAMES[:4], NAMES[4:]):
        paths = await engine.wave([(name, None, solve) for name in names])
        await engine.close_wave(paths)


async def collect(root, source, profile=maven_prefix.PROFILE):
    commands = maven_prefix.plan(source, profile)
    from evaluation.workloads.runner.run import read_trajectory
    raw = read_trajectory(root.parent / "upstream/sample/maven-rollout-tvcache/trajectory.json")
    check(raw["digest"] == source["sample_digest"], "different TVCache sample")
    clocks = {} if profile == deep.PROFILE else maven_prefix.source_clocks(raw)
    trace = maven_prefix.trace_header(source, clocks, profile)
    check(commands.keys() == set(NAMES) and all(len(steps) >= 2 for steps in commands.values())
          and trace["record_type"] == LABEL and trace["protocol"] and trace["capacity"] >= 4,
          "incomplete TVCache control")
    work, target, case = await ready(root / "upstream/target.json", "maven", "A", rollout=True)
    check(work == trace["input"] and target["build_id"] == rollout.BUILDS["A"]
          and target["require_prepared"] and target["persistent_shell"]
          and {name for _, name in socket.if_nameindex()} == {"lo"}, "unexpected A environment")
    out = root / "check"
    out.mkdir(mode=0o700)

    def factory(backend, _):
        return Engine(backend, out, trace, run=lambda engine: execute(engine, source, commands), wait="zero")

    result = await load_asb_runtime().run_case(case, work, dict(mode="campaign"), target, out,
                                               engine_factory=factory)
    clean(result)
    check(result["status"] == "PASS", "prefix check interrupted, inspect private receipts")


def verified(root, source):
    out = root / "check"
    trace, result = read(out / "trajectory.json"), read(out / "result.json")
    clean(result)
    validate(trace)
    work = trace["input"]
    check(trace.get("record_type") == LABEL and trace["reference"] == source
          and not (out / "first-divergence.json").exists(), "unexpected prefix trajectory")
    vms = result["evidence"]["vms"]
    check(result["status"] == "PASS" and result["variant"] == "A" and result["backend"] == "agentenv-upstream"
          and result["build_id"] == rollout.BUILDS["A"] and result["rollout_started"] and result["fair"]
          and result["wait"] == "zero" and result["effective"]["allow_internet_access"] is False
          and result["guest_cache_policy"] == "natural" and result["prepared_cache_verified"]
          and result["require_prepared"] and result["image_cache_reused"] and result["graph_id"] == trace["digest"]
          and result["input_digest"] == work["input_digest"] and result["image"] == work["spec"]["image"]
          and read(out / "request.json")["workload"] == work and len(vms) == 8
          and all(guest_size(v) == guest_size(work["spec"]) for v in vms), "wrong prefix check environment")
    load_asb_runtime()
    from zero_residency import audit_zero_residency
    audit_zero_residency(out, result)
    # Reconcile actual dispatch, full shell captures, VM identity and every retirement barrier.
    physical_paths(out, trace, result)
    return trace, result


def run(base, profile=maven_prefix.PROFILE):
    root = base / LABEL
    upstream = root / "upstream"
    source = original(base)
    config = read(upstream / "target.json")
    check(upstream.resolve() == upstream and {p.name for p in root.iterdir()} == {"upstream"}
          and not (upstream / "released").exists() and not (base / "controlled").exists()
          and config["runtime_root"] == str(upstream / "runtime")
          and config["image_cache_root"] == str(upstream / "prepared-caches"),
          "expected a fresh, separately prepared prefix check")
    # Keep the loopback registry relay. No provider worker is needed for this check.
    isolate_service(1).shutdown()
    asyncio.run(collect(root, source, profile))
    trace, _ = verified(root, source)
    release_cases(root, LABEL, [(LABEL, root / "check", trace["input"]["input_digest"])])


def export(base):
    from evaluation.workloads.tasks.maven import prefix_export

    require_offline()
    root = base / LABEL
    trace, result = verified(root, original(base))
    released = read(root / "upstream/released" / (LABEL + ".json"))
    rollout.clean(released["prepared"]["cleanup"])
    digest = identity(result)
    check(released["results"] == {LABEL: digest} and released["prepared"]["root"] == result["prepared_cache_root"],
          "wrong prefix release")
    return prefix_export.export(base, trace, digest)


def main(base, mode):
    check(not any(os.environ.get(k) for k in API_KEYS), "remove model credentials before prefix check")
    if mode == "offline-prefix-export":
        with sampling_lease():
            target = export(base)
            print(json.dumps(read(target / "audit/control.json"), sort_keys=True))
        return
    if mode in ("run", "deep"):
        with sampling_lease():
            run(base, deep.PROFILE if mode == "deep" else maven_prefix.PROFILE)
    isolated(base, "prefix-export", None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("mode", choices=("run", "deep", "export", "offline-prefix-export"))
    args = parser.parse_args()
    os.umask(0o077)
    check(os.getuid() == 0 and args.base == args.base.resolve(strict=True)
          and not args.base.is_relative_to(RUN.parents[1]) and not args.base.stat().st_mode & 0o067,
          "expected private absolute sampling batch under sudo")
    main(args.base, args.mode)
