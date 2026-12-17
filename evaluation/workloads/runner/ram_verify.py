"""Re-read committed RAM layers after VM teardown, outside the timed interval."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
import time

from evaluation.workloads.runner.events import check


def catalog(saves):
    """Keep each cut's chain in order, even when two snapshots share a layer."""
    layers, cuts = {}, []
    for save in saves:
        chain = save["ram_layers"]
        check(chain, "empty RAM layer chain")
        for layer in chain:
            digest, size = layer["digest"], layer["size"]
            check(re.fullmatch("sha256:[0-9a-f]{64}", digest) and type(size) is int and size > 0,
                  "invalid RAM descriptor")
            check(layers.setdefault(digest, size) == size, "inconsistent inherited RAM length")
        t = save["timing"]
        reused = t["ram_reused_bytes"]
        check(reused in (0, chain[-1]["size"]) and reused <= t["ram_stream_bytes"]
              and reused + t["ram_rehash_bytes"] + t["ram_ancestor_bytes"] == sum(
                  layer["size"] for layer in chain), "unexpected RAM digest accounting")
        cuts.append(dict(branch=save["branch_id"], chain=[layer["digest"] for layer in chain],
                         reused_bytes=reused, rehash_bytes=t["ram_rehash_bytes"]))
    check(cuts, "no RAM snapshots to verify")
    return dict(cuts=cuts, layers=layers, verified_bytes=sum(layers.values()))


def validate_timing(save, *, stream):
    """Check nested wall times without adding concurrent work twice."""
    catalog([save])
    t = save["timing"]
    check(all(type(v) is int and v >= 0 for v in t.values()), "invalid capture measurement")
    check(t["ram_zeroed_bytes"] <= t["ram_discarded_bytes"] <= t["ram_dirty_bytes"],
          "invalid RAM page counters")
    check(t["ram_scan_ns"] + t["ram_export_ns"] <= t["save_ns"]
          and t["ram_stream_tail_ns"] <= t["ram_export_ns"]
          and t["ram_stream_hash_ns"] <= t["ram_export_ns"], "invalid RAM export timings")
    check(t["ram_sync_ns"] <= t["ram_store_ns"]
          and t["ram_ancestor_ns"] + t["ram_rehash_ns"] + t["ram_store_ns"] <= t["ram_publish_ns"]
          and t["artifact_metadata_ns"] + t["ram_publish_ns"] == t["artifact_publish_ns"],
          "invalid RAM publish timings")
    if not stream:
        check(not (t["ram_stream_bytes"] or t["ram_stream_hash_ns"] or t["ram_stream_tail_ns"]),
              "unexpected RAM stream")


def verify_layers(directory, saves):
    """Validate each distinct managed file exactly once against the catalog."""
    directory = Path(directory).absolute()
    check(directory.resolve(strict=True) == directory, "redirected RAM layer directory")
    start = time.monotonic_ns()
    audit = catalog(saves)
    for digest, size in audit["layers"].items():
        path = directory / (digest.replace(":", "_") + ".overlaybd.commit")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(fd)
            check(stat.S_ISREG(before.st_mode) and before.st_size == size, "invalid RAM file")
            actual = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            after = path.lstat()
            check(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
                  and before.st_mtime_ns == after.st_mtime_ns and after.st_size == size,
                  "RAM file changed during verification")
            check(actual == digest, "committed RAM digest mismatch")
    return dict(audit, verify_ns=time.monotonic_ns() - start)


def validate_audit(result, proof):
    """Reconcile a saved proof with the run after the disposable files are gone."""
    check(all(proof[k] == result[k] for k in ("run_id", "graph_id", "build_id"))
          and proof["verify_ns"] > 0, "RAM digest receipt mismatch")
    expected = catalog(e for e in result["events"] if e["kind"] == "SNAPSHOT")
    check(all(proof[k] == v for k, v in expected.items()), "RAM verification differs from catalog")


def verify_run(root, out, result):
    """Only a successfully stopped integrated run can produce an audit receipt."""
    run = Path(result["runtime"])
    backend = result["backend"]
    check(result["status"] == "PASS" and result["service_cleanup"]["verified"]
          and re.fullmatch(r"idax-[a-z-]+", backend)
          and run.parent == Path(root).resolve() / "runtime" / backend
          and re.fullmatch("[0-9a-f]{16}", run.name), "unverified RAM run")
    audit = verify_layers(run / "service/snapshot-store/repository/managed-layers",
                          (e for e in result["events"] if e["kind"] == "SNAPSHOT"))
    audit.update(run_id=result["run_id"], graph_id=result["graph_id"], build_id=result["build_id"])
    # Never leave a partial receipt or replace a previous verification.
    with NamedTemporaryFile("w", dir=out) as dest:
        json.dump(audit, dest, indent=2)
        dest.write("\n")
        dest.flush()
        os.fsync(dest.fileno())
        os.link(dest.name, Path(out) / "ram-verified.json")
    return audit
