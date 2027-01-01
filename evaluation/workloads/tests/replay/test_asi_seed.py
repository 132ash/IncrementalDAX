"""Exercise upstream repeat and seed retirement with temporary files and no service."""
from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.setup.experiment import prepare, readiness
from evaluation.workloads.common.replay import receipts
from evaluation.workloads.runner.backends import BATCHED_REPORT_BUILD, UPSTREAM
from evaluation.workloads.runner.events import identity


@pytest.mark.parametrize("reuse", [False, True])
def test_upstream_converts_without_importing_idax_layers(tmp_path, monkeypatch, reuse):
    import asyncio
    from unittest.mock import AsyncMock
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    (tmp_path / "asi.json").write_text('{"task":"fasttext"}')
    monkeypatch.setattr(prepare, "asi_config", lambda *a: {})
    monkeypatch.setattr(prepare, "resolve_target", lambda *a: dict(manifest_path=str(manifest)))
    monkeypatch.setattr(readiness, "asi_manifest", lambda *a: {})
    monkeypatch.setattr(prepare, "prepare", AsyncMock())
    monkeypatch.setattr(prepare, "ready", AsyncMock(return_value=(
        dict(spec=dict(image=dict(reference="image"))), {}, None)))
    monkeypatch.setattr(prepare, "verify", lambda t: dict(root="A", spec=dict(images=["image"], storage_mode="overlaybd")))
    if reuse:
        graphs = {"fasttext-rollout-patr": "a", "fasttext-rollout-tvcache": "b"}
        (tmp_path / "asi.json").write_text(json.dumps(dict(task="fasttext", graphs=graphs)))
        (tmp_path / "anchor.json").touch()
        (upstream / "released").mkdir()
        release = upstream / "released/fasttext.json"
        release.write_text(json.dumps(dict(prepared=prepare.verify({}), results=graphs)))
    asyncio.run(prepare.prepare_asi(tmp_path / "seed", ["fasttext"]))
    prepare.prepare.assert_awaited_once_with(tmp_path / "seed", ["fasttext"])
    prepare.ready.assert_awaited_once_with(upstream / "target.json", "fasttext", "A", build=not reuse, replay=reuse)
    if reuse:
        release.write_text(json.dumps(dict(prepared={}, results=graphs)))
        with pytest.raises(ValueError, match="different upstream image"):
            asyncio.run(prepare.prepare_asi(tmp_path / "seed", ["fasttext"]))


@pytest.mark.parametrize("arm,variant,seed", [("A", "A", "upstream"), ("S", "S", "seed"), ("C", "I", "seed")])
def test_asi_repeats_use_the_correct_seed_and_no_clear(tmp_path, monkeypatch, arm, variant, seed):
    label = "pdf-rollout-bpo"
    name = label + "-r1-" + variant
    (tmp_path / "asi.json").write_text("{}")
    calls = []
    monkeypatch.setattr(prepare, "asi_config", lambda *args: {})
    monkeypatch.setattr(readiness, "asi_manifest", lambda *args: {})
    monkeypatch.setattr(readiness, "prepared_info", lambda *args: ("build", []))
    monkeypatch.setattr(readiness, "settle", lambda *args: [])

    def launch(command, *, check):
        calls.append(command)
        if "repeat" in command:
            command[-1].mkdir()
        else:
            folder = tmp_path / name / "replay" / label / arm
            folder.mkdir(parents=True)
            (folder / "result.json").write_text(json.dumps(dict(
                status="PASS", build_id="build", service_cleanup=dict(verified=True),
                pre_run_backing_resident_bytes=0, memory_events=dict(max=0), cg_events=dict(max=0))))

    monkeypatch.setattr(readiness, "subprocess", SimpleNamespace(run=launch))
    opts = dict(asi=True, expected_build=BATCHED_REPORT_BUILD, caps={label: 12},
                graph_paths={label: tmp_path / (label + ".json")}, quiet_intervals=20)
    with pytest.raises(ValueError):
        readiness.execute(tmp_path, name, [(label, arm)], clear=True, **opts)
    assert not calls
    readiness.execute(tmp_path, name, [(label, arm)], **opts)
    first, run = calls
    assert first == [readiness.RUN, "repeat", tmp_path / seed, tmp_path / name]
    tail = [arm, "--wait", "zero", "--cap", "12"] + (["--handoff", "indexed"] if arm == "C" else [])
    assert run[run.index(arm):] == tail and "--clear-cache" not in run


def test_asi_upstream_only_release_preserves_foreign_references(tmp_path, monkeypatch):
    label = "pdf-rollout-bpo"
    batch = tmp_path / (label + "-r1-A")
    folder = batch / "replay" / label / "A"
    caches = tmp_path / "upstream/prepared-caches"
    runtime = batch / "runtime" / UPSTREAM / ("9" * 16)
    spec = dict(backend=UPSTREAM, build_id="A", guest_kernel_sha256="kernel", storage_mode="overlaybd",
                images=["image"])
    key = sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    root = caches / UPSTREAM / (key[:16] + "-" + "1" * 12)
    pointer = root.parent / (key + ".json")
    for directory in (folder, root, runtime):
        directory.mkdir(parents=True)
    monkeypatch.setattr(receipts, "asi_config", lambda *args: dict(image_cache_root=str(caches)))
    monkeypatch.setattr(receipts, "asi_manifest", lambda *args: dict(
        build_id="A", artifacts=dict(kernel=dict(sha256="kernel"))))
    monkeypatch.setattr(receipts, "load_asb_runtime", lambda: SimpleNamespace(writer_lock=nullcontext))
    checked = []
    monkeypatch.setattr(receipts, "idle", checked.append)
    (tmp_path / "asi.json").write_text(json.dumps(dict(task="pdf", digest="graph", order="SIA", reused={})))
    files = []
    for name in ("body", "meta.json"):
        path = root / name
        path.write_bytes(b"{}")
        path.chmod(0o444)
        st = path.stat()
        files.append(dict(path=name, metadata=name.endswith(".json"), device=st.st_dev, inode=st.st_ino,
                          size=st.st_size, mtime_ns=st.st_mtime_ns))
    (runtime / "body").hardlink_to(root / "body")
    flush = [dict(scope="preparation", durable_flush="unknown", backend=UPSTREAM, build_id="A",
                  boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())]
    prep = dict(root=str(root), spec=spec, files=files, flush_audits=flush, cleanup=dict(credentials_removed=True))
    result = dict(backend=UPSTREAM, runtime=str(runtime), status="PASS", batch=batch.name,
                  graph_id="graph", build_id="A", image=dict(reference="image"),
                  service_cleanup=dict(verified=True, credentials_removed=True),
                  prepared_cache_key=key, prepared_cache_root=str(root))
    cache = dict(prepared_cache_key=key, prepared_cache_root=str(root),
                 files=[dict(files[0], shared=True, path=str(runtime / "body"))])
    for path, data in ((pointer, prep), (root / "prepared.json", prep), (root / "flush-audits.json", flush),
                       (root / "preparation-cleanup.json", prep["cleanup"]), (folder / "result.json", result),
                       (folder / "prepared-cache.json", cache)):
        path.write_text(json.dumps(data))
    row = dict(result_sha256=sha256((folder / "result.json").read_bytes()).hexdigest(),
               backing=identity(readiness.backing(folder)[2]))
    with pytest.raises(ValueError, match="not audited"):
        receipts.release_asi_seed(tmp_path, upstream_only=True)
    receipts.release_runtime(folder, row)
    assert checked == [runtime] and not runtime.exists() and root.is_dir()
    extra = tmp_path / "other-user"
    extra.hardlink_to(root / "body")
    with pytest.raises(ValueError, match="referenced ASI"):
        receipts.release_asi_seed(tmp_path, upstream_only=True)
    assert root.exists() and pointer.exists() and not (tmp_path / "asi-seeds-released.json").exists()
    extra.unlink()
    receipts.release_asi_seed(tmp_path, upstream_only=True)
    assert not root.exists() and not pointer.exists()
    assert receipts.read(tmp_path / "asi-seeds-released.json") == {"A": prep}
