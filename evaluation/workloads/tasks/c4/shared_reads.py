"""Narrow admission for the independent C4 shared reader measurement."""
import json

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.runner.backends import (
    DERIVATIVES, SHARED_READS_BUILD, SHARED_READ_BUILDS,
)
from evaluation.workloads.runner.events import check

LABEL = "c4-rollout-bpo"
GROUP = LABEL + "-shared-reads-I"
DIGEST = "4dcd9e11f6b566ef362196cf92adaac8111dd1ec269d30e7e1c1588a3b8ac524"
ORDER = [(LABEL, "C")]
READER_FLAGS = frozenset().union(*(DERIVATIVES[b] for b in SHARED_READ_BUILDS)).difference(
    DERIVATIVES[SHARED_READS_BUILD])


def authorize(args, graph, build=SHARED_READS_BUILD):
    """Called after normal full-inventory approval. No solo, probes or S/D."""
    from evaluation.setup.experiment.readiness import validate_ready

    base = args.replay.parents[1]
    batch = base / GROUP
    check(graph["digest"] == DIGEST and graph["task"] == "c4" and graph["strategy"] == "rollout-bpo"
          and args.arm == "C" and args.handoff == "indexed" and args.cap == 12
          and args.replay == base / "frozen" / (LABEL + ".json") and args.target == batch / "target.json"
          and args.out == batch / "replay" / LABEL / "C" and not args.out.exists(),
          "expected a separate full C4 shared reader trial")
    manifest = json.loads((base / "manifest.json").read_bytes())
    trial = json.loads((base / "shared-reads.json").read_bytes())
    check(manifest["build_id"] == build_identity(manifest) == trial["build"]
          and build in SHARED_READ_BUILDS and manifest["standard_kvm"]["build"] == build
          and all(manifest["standard_kvm"].get(key, False) is (key in DERIVATIVES[build])
                  for key in READER_FLAGS)
          and manifest["standard_kvm"]["shared_reads"] is True and trial["digest"] == DIGEST,
          "shared reader trial identity changed")
    validate_ready(batch, manifest, ORDER, 20)
