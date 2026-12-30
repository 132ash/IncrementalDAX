"""Keep online collection, offline compilation, and audited replay in separate processes."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sysconfig

from evaluation.workloads.common.graphs.portable import export_rollouts
from evaluation.workloads.common.sampling.request_queue import STATE, CODEX_STATE, RequestQueue, sampling_lease
from evaluation.workloads.common.graphs.rollout_inventory import (
    CODEX_REGISTRATION,
    FLASH_REGISTRATION,
    PILOT_TASKS,
    approved,
    check_registration,
    register,
)
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.main_report import cleanup_verified
from evaluation.workloads.runner.run import read_trajectory
from evaluation.setup.experiment.readiness import CPUS, RUN
from evaluation.workloads.common.graphs.sampling import (
    INVALID_RECEIPT,
    prepare_freeze,
    tables,
    verify_manifest,
    write_audit,
)

PIN = ["numactl", "--physcpubind=" + CPUS, "--membind=0"]


def verified(source):
    result = json.loads((source / "result.json").read_bytes())
    check(result["variant"] == "A" and cleanup_verified(result) and result["status"] == "PASS",
          "failed or live sample")
    raw = read_trajectory(source / "trajectory.json")
    check(raw["digest"] == result["graph_id"] and source.name == raw["task"] + "-" + raw["strategy"]
          and not raw.get("digests_only"), "wrong graph in sample directory")
    return raw


def archive_failure(upstream, source):
    """Only archive a closed failed attempt. Never replace an existing result."""
    receipt = source / "result.json"
    if not receipt.is_file():
        return
    result = json.loads(receipt.read_bytes())
    if result["status"] != "FAIL":
        return
    check(result["variant"] == "A" and cleanup_verified(result), "unverified failed sample cleanup")
    flash = (upstream.parent / FLASH_REGISTRATION).exists()
    if flash or (upstream.parent / CODEX_REGISTRATION).exists():
        from evaluation.workloads.common.sampling.provenance import clean
        from evaluation.workloads.common.sampling.release import idle
        clean(result)
        idle(upstream)
        idle(upstream.parent / ("flash" if flash else "cli"))
    archive = upstream / "failed"
    archive.mkdir(mode=0o700, exist_ok=True)
    count = len(list(archive.glob(source.name + "-*")))
    dest = archive / f"{source.name}-{count+1}"
    check(not dest.exists(), "failed sample already archived")
    source.rename(dest)


def probe(base):
    from evaluation.workloads.common.sampling import flash
    check_registration(base, flash=True, online=True)
    with sampling_lease() as state:
        path = base / "flash/probe.jsonl"
        if not path.exists():
            client = flash.client(path, "probe", RequestQueue(state), native=True)
            asyncio.run(client.decide(flash.NATIVE_PROBE, "probe"))
        flash.verify_probe(base, native=True)


def collect(base):
    from evaluation.workloads.common.sampling.flash import verify_probe
    from evaluation.workloads.runner.run import next_sample
    from evaluation.workloads.common.sampling.release import release_completed

    expected = check_registration(base, flash=True, online=True)
    verify_probe(base, native=True)
    key = os.environ.pop("EPCC_API_KEY", "").strip()
    check(key and not any(c.isspace() for c in key), "missing EPCC credential")
    upstream = base / "upstream"
    check((upstream / "target.json").is_file() and not (base / "frozen").exists(),
          "expected an initialized online batch")
    env = {k: os.environ[k] for k in ("PATH", "LANG", "SUDO_UID", "SUDO_GID", "SUDO_USER") if k in os.environ}
    proxy = {k: os.environ[k] for k in ("HTTPS_PROXY", "NO_PROXY") if k in os.environ}
    prior = tables(base, before_freeze=True, report_incomplete=True)
    check(all(r["status"] in ("failed", "missing", "sampled") for r in prior["manifest"]),
          "unresolved raw trajectory or ledger")
    prepared = set()
    last_graph = {r["task"]: r["graph"] for r in expected}
    for row in expected:
        label, task = row["graph"], row["task"]
        source = upstream / "sample" / label
        if source.exists():
            verified(source)
            continue
        next_sample(base, label)
        if task not in prepared:
            subprocess.run([*PIN, RUN, "prepare", upstream, "A", task], check=True, env=env)
            prepared.add(task)
        print("Sampling", label, flush=True)
        try:
            subprocess.run([*PIN, RUN, "sample", upstream, task, row["strategy"], str(row["capacity"])],
                           check=True, env=dict(env, **proxy, EPCC_API_KEY=key))
        except (subprocess.CalledProcessError, KeyboardInterrupt):
            archive_failure(upstream, source)
            raise
        verified(source)
        if label == last_graph[task]:
            release_completed(base, task)


def isolated(base, stage, output):
    """Separate mount, network and PID namespaces. Only the batch and queue are writable."""
    state = CODEX_STATE if (base / CODEX_REGISTRATION).is_file() else STATE

    repo = RUN.parents[1]
    check(base.parent != Path("/") and not repo.is_relative_to(base)
          and not (base / ".codex").exists() and not (base / "auth.json").exists(),
          "expected a standalone private batch")
    if output is not None:
        check(output.parent == base and not output.exists(), "expected a new report under the batch")
    state.mkdir(mode=0o700, exist_ok=True)
    # Debian's NumPy libraries use links through /etc/alternatives. Resolve
    # just these links under the existing read-only /usr mount.
    arch = sysconfig.get_config_var("MULTIARCH")
    lib = Path("/usr/lib") / arch
    libraries = dict.fromkeys(str(p.resolve().parent) for name in ("libblas.so.3", "liblapack.so.3")
                              if (p := lib / name).is_file() and p.resolve().is_relative_to("/usr"))
    module = ("evaluation.workloads.tasks.maven.prefix_check" if stage == "prefix-export"
              else "evaluation.workloads.common.sampling.collect")
    command = ["/usr/bin/bwrap", "--unshare-net", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
               "--die-with-parent", "--clearenv",
               *(["--setenv", "LD_LIBRARY_PATH", ":".join(libraries)] if libraries else []),
               "--setenv", "HOME", "/empty", "--setenv", "PATH", "/usr/bin:/bin", "--dir", "/empty",
               "--proc", "/proc", "--dev", "/dev", "--dir", "/tmp", "--ro-bind", "/usr", "/usr",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
               "--ro-bind", repo, repo, "--bind", base, base, "--bind", state, state,
               "--chdir", repo, "/usr/bin/python3", "-EBu", "-m", module,
               base, "offline-" + stage]
    if output is not None:
        command.append(output)
    os.execv(command[0], command)


def offline(base, output):
    from evaluation.workloads.isolation import require_offline

    require_offline()
    with sampling_lease(CODEX_STATE if (base / CODEX_REGISTRATION).is_file() else STATE):
        if output is not None:
            write_audit(base, output)
            return
        if (base / "audit").exists():
            approved(base)
            report = tables(base)
            verify_manifest(base, report["manifest"])
            check(all(r["status"] == "frozen" for r in report["manifest"]), "changed raw receipts")
            return
        try:
            check_registration(base, flash=True)
            verified_batch = prepare_freeze(base)
        except INVALID_RECEIPT:
            # A gap report cannot authorize replay. Keep the audit/ name for a complete batch.
            import tempfile
            with tempfile.TemporaryDirectory(dir=base, prefix=".check-") as temp:
                report = Path(temp) / "gaps"
                try:
                    write_audit(base, report)
                finally:
                    if report.is_dir():
                        dest = base / ("gaps-" + Path(temp).name.removeprefix(".check-"))
                        report.rename(dest)
                        print("Incomplete batch report", dest, flush=True)
            raise
        export_rollouts(base, verified_batch)
        write_audit(base, base / "audit")
        approved(base)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("stage", choices=("register", "review", "decide", "probe", "sample", "audit", "freeze", "offline-audit",
                                          "log4j", "offline-log4j", "maven-diagnostics", "offline-maven-diagnostics",
                                          "guest-files", "offline-guest-files",
                                          "tool-diagnostics", "offline-tool-diagnostics",
                                          "offline-freeze", "client-check", "maven-check", "client-report",
                                          "offline-client-report"))
    parser.add_argument("output", nargs="?", type=Path)
    parser.add_argument("--pilot", choices=PILOT_TASKS)
    parser.add_argument("--codex-design", action="store_true")
    args = parser.parse_args()
    if args.codex_design and (args.stage != "register" or args.pilot != "c4"):
        parser.error("--codex-design requires register --pilot c4")
    if args.pilot and args.stage != "register":
        parser.error("only register accepts --pilot")
    check(os.getuid() == 0 and args.base.is_absolute() and args.base == args.base.resolve(strict=True)
          and not args.base.is_relative_to(RUN.parents[1]) and not args.base.stat().st_mode & 0o067,
          "expected private absolute sampling batch under sudo")
    check(args.stage.endswith("audit") == bool(args.output), "only audit requires an output directory")
    os.umask(0o077)
    try:
        if args.stage in ("client-check", "maven-check"):
            from evaluation.workloads.common.sampling.client_check import run
            run(args.base, maven=args.stage == "maven-check")
        elif args.stage == "offline-client-report":
            from evaluation.workloads.isolation import require_offline
            from evaluation.workloads.common.sampling.client_check import report
            require_offline()
            with sampling_lease():
                summary = report(args.base)
                print(json.dumps(summary, sort_keys=True))
                check(summary["verified"], "delivery failed, retain the original validation trace")
        elif args.stage == "register":
            register(args.base, flash=True, pilot=args.pilot, design=args.codex_design)
        elif args.stage in ("review", "decide"):
            import sys
            from .design import answer
            answer(args.base, json.load(sys.stdin) if args.stage == "decide" else None)
        elif args.stage == "probe":
            probe(args.base)
        elif args.stage == "sample":
            collect(args.base)
        elif args.stage in ("offline-guest-files", "offline-tool-diagnostics"):
            from evaluation.workloads.isolation import require_offline
            from evaluation.workloads.common.replay.replay import GUEST_FILES, TOOL_DIAGNOSTICS
            from evaluation.workloads.common.graphs.sampling import comparison_export
            require_offline()
            with sampling_lease():
                comparison_export(args.base, GUEST_FILES if args.stage == "offline-guest-files" else TOOL_DIAGNOSTICS)
        elif args.stage in ("offline-log4j", "offline-maven-diagnostics"):
            from evaluation.workloads.isolation import require_offline
            from evaluation.workloads.common.graphs.sampling import log4j_projection
            require_offline()
            with sampling_lease():
                log4j_projection(args.base, diagnostics=args.stage == "offline-maven-diagnostics")
        elif args.stage.startswith("offline-"):
            offline(args.base, args.output)
        else:
            isolated(args.base, args.stage, args.output)
    except ValueError as error:
        parser.exit(1, str(error) + "\n")
