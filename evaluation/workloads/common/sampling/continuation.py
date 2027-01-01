"""Extend a closed, audited BPO registration in a fresh private directory."""
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from evaluation.workloads.common.graphs import corpus, rollout_inventory as inventory
from evaluation.workloads.common.graphs.portable import portable
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.run import read_graph
from . import derived, design, flash, provenance


def anchor(base, digest):
    path = base / "anchor.json"
    graph = read_graph(path)
    check(path.read_bytes() == canonical(graph) + b"\n" and graph["digest"] == digest
          and graph["strategy"] == "rollout-bpo", "different continuation BPO")
    return graph


def extend(name, dest):
    """Keep the batch ID, source decisions and their accounting. Never edit the donor."""
    task = corpus.task(name)
    check(name != "c4" and dest.is_absolute() and dest == dest.resolve()
          and not dest.is_relative_to(corpus.WORKLOADS.parents[1])
          and not dest.exists() and not dest.is_symlink(), "use a fresh private continuation")
    sample = corpus.SOURCES[name][0]
    source = Path(f"/data/idax-{task}-derived-{sample}")
    original = inventory.check_registration(source, flash=True)
    first, = original
    label = first["graph"]
    folder = source / "upstream/sample" / label
    check(first["task"] == task and first["scope"] in derived.SCOPES
          and not any((source / "upstream/failed").glob("*")), "incomplete original registration")
    flash.verify_probe(source, native=True)
    raw, result = provenance.upstream_sample(source, label)
    inventory.check_binding(raw, original)
    derived.load(source, raw)
    design.check_journal(folder, raw, result)
    provenance.physical_paths(folder, raw, result)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        root = Path(tmp) / name
        corpus.export(name, root)
        (root / "frozen" / (label + ".json")).rename(root / "anchor.json")
        graph = anchor(root, corpus.verify(name)["digest"])
        check(portable(raw) == (inventory.sampling_view(graph) if "tool_edit" in graph else graph),
              "unverified BPO revision or sample")
        expected = inventory.registration(**dict(inventory._scope(first), continued_from=graph["digest"]))
        inventory.check_binding(graph, expected)
        shutil.rmtree(root / "audit")
        shutil.rmtree(root / "frozen")
        for name_in in ("source.json", "flash/probe.jsonl", "upstream/costs/" + label + ".jsonl"):
            (root / name_in).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name_in, root / name_in)
        shutil.copytree(folder, root / "upstream/sample" / label)
        (root / inventory.FLASH_REGISTRATION).write_bytes(canonical(expected) + b"\n")
        inventory.check_registration(root, flash=True, online=True)
        root.rename(dest)
