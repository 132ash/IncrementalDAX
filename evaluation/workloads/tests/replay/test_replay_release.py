"""Exercise per-cell retention policy without deleting any runtime or starting a service."""
from contextlib import nullcontext
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from evaluation.workloads.runner.backends import BRANCH_VARIANTS, CLEAR_BUILD
from evaluation.workloads.runner.events import identity
from evaluation.workloads.common.replay import cost, receipts
from evaluation.checkpoint.rollout import pages


def test_replay_release_requires_verified_idle_run_and_independent_backing(tmp_path, monkeypatch):
    backend = BRANCH_VARIANTS["S"]
    batch = tmp_path / "graph-r1-S"
    folder = batch / "replay/graph/S"
    root = tmp_path / "seed/prepared-caches" / backend / "image"
    runtime = batch / "runtime" / backend / ("a" * 16)
    for directory in (folder, root, runtime):
        directory.mkdir(parents=True)
    prep = dict(root=str(root), spec=dict(backend=backend), files=[])
    for name in ("body", "meta.json"):
        path = root / name
        path.write_bytes(b"data")
        path.chmod(0o444)
        stat = path.stat()
        prep["files"].append(dict(path=name, metadata=name.endswith(".json"), device=stat.st_dev,
                                  inode=stat.st_ino, size=stat.st_size, mtime_ns=stat.st_mtime_ns))
    (runtime / "body").hardlink_to(root / "body")
    (root / "prepared.json").write_text(json.dumps(prep))
    payload, _ = receipts.inventory(prep)
    (folder / "prepared-cache.json").write_text(json.dumps(dict(files=[dict(path=str(runtime / "body"))])))
    result = dict(backend=backend, runtime=str(runtime), prepared_cache_root=str(root), status="PASS",
                  batch=batch.name, service_cleanup=dict(verified=True, credentials_removed=True))

    def write(**changes):
        raw = json.dumps(dict(result, **changes)).encode()
        (folder / "result.json").write_bytes(raw)
        return dict(result_sha256=sha256(raw).hexdigest(), backing=identity(sorted(payload.values())))

    actions = []
    monkeypatch.setattr(receipts, "load_asb_runtime", lambda: SimpleNamespace(writer_lock=nullcontext))
    monkeypatch.setattr(receipts, "shutil", SimpleNamespace(rmtree=actions.append))
    monkeypatch.setattr(receipts, "idle", lambda _: pytest.fail("unverified runtime selected"))
    for changes in (dict(status="FAIL"), dict(runtime=str(root)), dict(service_cleanup=dict(verified=False)),
                    dict(runtime=str(runtime.with_name("b" * 16)))):
        with pytest.raises(ValueError):
            receipts.release_runtime(folder, write(**changes))
    row = write()
    for bad in (dict(row, backing="different"), dict(row, result_sha256="other")):
        with pytest.raises(ValueError):
            receipts.release_runtime(folder, bad)

    def busy(_):
        raise ValueError("active mapping")
    monkeypatch.setattr(receipts, "idle", busy)
    with pytest.raises(ValueError, match="active mapping"):
        receipts.release_runtime(folder, row)
    proof = batch / "runtime-released.json"
    assert not actions and not proof.exists()
    monkeypatch.setattr(receipts, "idle", lambda directory: actions.append(("idle", directory)))
    receipts.release_runtime(folder, row)
    assert actions == [("idle", runtime), runtime] and receipts.read(proof) == row


@pytest.mark.parametrize("run", [True, False])
def test_new_diagnostic_and_timed_cells_release_before_next_launch(tmp_path, monkeypatch, run):
    source = tmp_path / "frozen/graph.json"
    graph = dict(waves=[], digest="graph")
    actions = []
    ticks = iter(range(1, 30, 2))
    for module in (cost, pages):
        monkeypatch.setattr(module, "read_graph", lambda _: graph)
        monkeypatch.setattr(module, "release_runtime", lambda path, row: actions.append(("release", path.name)))
    monkeypatch.setattr(cost, "approved_rollout", lambda *a: [source])
    monkeypatch.setattr(cost, "shared_seed", lambda _: None)
    monkeypatch.setattr(pages, "build_identity", lambda _: "build")
    manifest = dict(build_id="build", standard_kvm=dict(build=CLEAR_BUILD))

    def audit(*args):
        start = next(ticks)
        actions.append(("audit", args[0].name[-1]))
        return {}, dict(precheck_ns=start, finish_ns=start+1, result_sha256=str(start), backing="same",
                        build="build", digest="graph", calls=1, saves=0, ends=1, passed=1)

    async def diagnose(seed, batch, variant, source):
        actions.append(("start", variant))

    monkeypatch.setattr(pages, "diagnose", diagnose)
    monkeypatch.setattr(pages, "audit", audit)
    monkeypatch.setattr(cost, "execute", lambda base, name, *a, **kw: actions.append(("start", name[-1])))
    monkeypatch.setattr(cost, "report", lambda base, batch, *a: (audit(batch)[1], []))
    batches = [tmp_path / ("graph-diag-" + label) for label in pages.ARMS]
    batches[1].mkdir()
    (tmp_path / "graph-r1-D").mkdir()
    pages.report(source, batches, manifest, run=run)
    cost.matrix(tmp_path, source, ["r1"], run=run)
    expected = ([("start", "S"), ("audit", "S"), ("release", "S"), ("audit", "D"),
                 ("start", "I"), ("audit", "I"), ("release", "C")] if run
                else [("audit", label) for label in "SDI"])
    assert actions == expected * 2
