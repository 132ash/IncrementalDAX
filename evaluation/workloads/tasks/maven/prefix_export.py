"""Publish an offline Maven prefix control alongside the immutable sampled batch."""
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluation.workloads import isolation
from evaluation.workloads.common.sampling.flash import MAVEN_SCHEDULE
from evaluation.workloads.common.sampling.model_client import assert_no_secrets
from evaluation.workloads.common.graphs.rollout_inventory import approved, control_receipt
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.common.graphs import sampling


def export(base, trace, result_digest):
    """Recheck the private source receipts, then publish only replay inputs and public digests."""
    from evaluation.workloads.tasks.maven import maven_prefix

    isolation.require_offline()
    tv, bpo, patr = approved(base, scope="maven")
    source = read_graph(tv)
    check(source.get("schedule") == MAVEN_SCHEDULE and "control" not in source,
          "expected the original Maven batch")
    sampling.verify_manifest(base, sampling.tables(base)["manifest"])
    manifest = (base / "audit/manifest.csv").read_bytes()
    graph = maven_prefix.build(source, trace, result_digest)
    assert_no_secrets(graph)
    check(graph["control"]["base_digest"] == source["digest"]
          and graph["control"]["result_digest"] == result_digest
          and graph["control"]["trace_digest"] == trace["digest"]
          and maven_prefix.original(graph) == source, "different Maven prefix source or check")
    receipt = control_receipt(graph, manifest)
    inputs = tv.parent / "maven.input.json"
    files = {f"frozen/{p.name}": p.read_bytes() for p in (inputs, bpo, patr)}
    files.update({f"frozen/{tv.name}": canonical(graph) + b"\n",
                  "audit/manifest.csv": manifest,
                  "audit/control.json": canonical(receipt) + b"\n"})
    target = base / "controlled"
    check(target.resolve() == target, "invalid prefix export location")
    if target.exists():
        # A repeat is strictly read-only, even if a different check would pass.
        check(all((target / name).is_file() and (target / name).read_bytes() == payload
                  for name, payload in files.items()), "changed Maven prefix export")
        approved(target, scope="maven")
    else:
        with TemporaryDirectory(dir=base, prefix=".prefix-") as tmp:
            stage = Path(tmp) / "controlled"
            stage.mkdir(mode=0o700)
            for name, payload in files.items():
                path = stage / name
                path.parent.mkdir(mode=0o700, exist_ok=True)
                with path.open("xb") as out:
                    out.write(payload)
            approved(stage, scope="maven")
            stage.rename(target)
    return target
