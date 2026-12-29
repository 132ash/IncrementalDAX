"""Keep online collection, offline compilation, and audited replay in separate processes."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from evaluation.workloads.portable import export_rollouts, portable
from evaluation.workloads.request_queue import sampling_lease
from evaluation.workloads.rollout_inventory import CODEX_REGISTRATION, approved, register, registration
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.main_report import cleanup_verified
from evaluation.workloads.runner.run import read_graph, read_trajectory
from improvements.readiness.scripts.run import CPUS, RUN
from .sampling import INVALID_RECEIPT, prepare_freeze, tables, verify_manifest, write_audit

PIN = ["numactl", "--physcpubind=" + CPUS, "--membind=0"]
KEYS = ("EPCC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY")


def verified(source):
    result = json.loads((source / "result.json").read_bytes())
    check(result["variant"] == "A" and cleanup_verified(result) and result["status"] == "PASS",
          "failed or live sample")
    if (source / "trajectory.json").exists():
        raw = read_trajectory(source / "trajectory.json")
    else:
        raw = read_graph(source / "graph.json")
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
    if (upstream.parent / CODEX_REGISTRATION).exists():
        from improvements.llm.scripts.provenance import clean
        from .release import idle
        clean(result)
        idle(upstream)
        idle(upstream.parent / "cli")
    archive = upstream / "failed"
    archive.mkdir(mode=0o700, exist_ok=True)
    count = len(list(archive.glob(source.name + "-*")))
    dest = archive / f"{source.name}-{count+1}"
    check(not dest.exists(), "failed sample already archived")
    source.rename(dest)


def collect(base):
    upstream = base / "upstream"
    check((upstream / "target.json").is_file(), "initialize the upstream batch first")
    check(not (base / "frozen").exists(), "offline compilation has already started")
    register(base)
    prior = tables(base, quarantine_overflow=True, report_incomplete=True)
    check(all(r["status"] in ("failed", "missing", "missing_frozen") for r in prior["manifest"]),
          "incomplete prior ledger or unverified failure")
    key = os.environ.pop("EPCC_API_KEY", "")
    check(key and not any(c.isspace() for c in key), "missing EPCC credential")
    env = {k: v for k, v in os.environ.items() if k not in KEYS}
    prepared = set()
    for row in registration():
        label, task = row["graph"], row["task"]
        source = upstream / "sample" / label
        if source.exists():
            verified(source)
            continue
        if task not in prepared:
            subprocess.run([*PIN, RUN, "prepare", upstream, "A", task], check=True, env=env)
            prepared.add(task)
        print("Sampling", label, flush=True)
        try:
            subprocess.run([*PIN, RUN, "sample", upstream, task, row["strategy"], str(row["capacity"])],
                           check=True, env=dict(env, EPCC_API_KEY=key))
        except (subprocess.CalledProcessError, KeyboardInterrupt):
            archive_failure(upstream, source)
            raise
        verified(source)


def freeze(base):
    check(not any(os.environ.get(k) for k in KEYS), "remove credentials before offline compilation")
    with sampling_lease():
        labels = prepare_freeze(base)
        for label in labels:
            source = base / "upstream/sample" / label
            target = base / "frozen" / (label + ".json")
            if not target.exists():
                subprocess.run([RUN, "freeze", source / "graph.json", target.parent], check=True)
            check(portable(verified(source)) == read_graph(target), "freeze failed to reproduce source")
        write_audit(base, base / "audit", quarantine_overflow=True)
        approved(base)


def collect_codex(base):
    from evaluation.workloads.codex_provider import verify_probe
    from .release import release_completed
    from evaluation.workloads.rollout_inventory import check_registration
    from evaluation.workloads.runner.run import next_codex_sample

    check_registration(base, codex=True)
    verify_probe(base)
    upstream = base / "upstream"
    check((upstream / "target.json").is_file() and not (base / "frozen").exists(),
          "expected an initialized online batch")
    env = {k: os.environ[k] for k in ("PATH", "LANG", "SUDO_UID", "SUDO_GID", "SUDO_USER") if k in os.environ}
    proxy = {k: os.environ[k] for k in ("HTTPS_PROXY", "NO_PROXY") if k in os.environ}
    prior = tables(base, before_freeze=True, report_incomplete=True)
    check(all(r["status"] in ("failed", "missing", "sampled") for r in prior["manifest"]),
          "unresolved raw trajectory or ledger")
    prepared = set()
    for row in registration(codex=True):
        label, task = row["graph"], row["task"]
        source = upstream / "sample" / label
        if source.exists():
            verified(source)
            continue
        next_codex_sample(base, label)
        if task not in prepared:
            subprocess.run([*PIN, RUN, "prepare", upstream, "A", task], check=True, env=env)
            prepared.add(task)
        print("Sampling", label, flush=True)
        try:
            subprocess.run([*PIN, RUN, "sample", upstream, task, row["strategy"], str(row["capacity"])],
                           check=True, env={**env, **proxy})
        except (subprocess.CalledProcessError, KeyboardInterrupt):
            archive_failure(upstream, source)
            raise
        verified(source)
        if row["strategy"] == "rollout-patr":
            release_completed(base, task)


def isolated(base, stage, output):
    """Separate mount, network and PID namespaces. Only the batch and queue are writable."""
    from evaluation.workloads.request_queue import CODEX_STATE

    repo = RUN.parents[1]
    check(base.parent != Path("/") and not repo.is_relative_to(base)
          and not (base / ".codex").exists() and not (base / "auth.json").exists(),
          "expected a standalone private batch")
    if output is not None:
        check(output.parent == base and not output.exists(), "expected a new report under the batch")
    CODEX_STATE.mkdir(mode=0o700, exist_ok=True)
    command = ["/usr/bin/bwrap", "--unshare-net", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
               "--die-with-parent", "--clearenv",
               "--setenv", "HOME", "/empty", "--setenv", "PATH", "/usr/bin:/bin", "--dir", "/empty",
               "--proc", "/proc", "--dev", "/dev", "--dir", "/tmp", "--ro-bind", "/usr", "/usr",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
               "--ro-bind", repo, repo, "--bind", base, base, "--bind", CODEX_STATE, CODEX_STATE,
               "--chdir", repo, "/usr/bin/python3", "-EBu", "-m", "improvements.rollouts.scripts.collect",
               base, "offline-" + stage]
    if output is not None:
        command.append(output)
    os.execv(command[0], command)


def offline(base, output):
    from evaluation.workloads.codex_provider import STATE, require_offline
    from evaluation.workloads.rollout_inventory import check_registration

    require_offline()
    with sampling_lease(STATE):
        if output is not None:
            write_audit(base, output)
            return
        if (base / "audit").exists():
            check(len(approved(base)) == 24, "existing export is incomplete")
            report = tables(base)
            verify_manifest(base, report["manifest"])
            check(all(r["status"] == "frozen" for r in report["manifest"]), "changed raw receipts")
            return
        try:
            check_registration(base, codex=True)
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
    parser.add_argument("stage", choices=("codex-register", "codex-probe", "codex-sample", "codex-audit",
                                         "codex-freeze", "offline-audit", "offline-freeze"))
    parser.add_argument("output", nargs="?", type=Path)
    args = parser.parse_args()
    check(os.getuid() == 0 and args.base.is_absolute() and args.base == args.base.resolve(strict=True)
          and not args.base.is_relative_to(RUN.parents[1]) and not args.base.stat().st_mode & 0o067,
          "expected private absolute sampling batch under sudo")
    check(args.stage.endswith("-audit") == bool(args.output), "only audit requires an output directory")
    os.umask(0o077)
    try:
        if args.stage == "codex-register":
            register(args.base, codex=True)
        elif args.stage == "codex-probe":
            from evaluation.workloads.codex_provider import probe
            probe(args.base)
        elif args.stage == "codex-sample":
            collect_codex(args.base)
        elif args.stage.startswith("offline-"):
            offline(args.base, args.output)
        else:
            isolated(args.base, args.stage.removeprefix("codex-"), args.output)
    except ValueError as error:
        parser.exit(1, str(error) + "\n")
