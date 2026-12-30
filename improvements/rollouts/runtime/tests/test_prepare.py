"""Offline checks for shared immutable image preparation across two builds."""
import json
import os
from pathlib import Path

import pytest

from evaluation.workloads.runner.backends import BRANCH_VARIANTS
from evaluation.setup.experiment.prepare import SWITCHES, inventory, normalized_metadata, pair, recipe, verify


def spec(arm, build, guest, binary="server-hash"):
    env = dict.fromkeys(SWITCHES, "off" if arm == "S" else "on")
    spec = dict(backend=BRANCH_VARIANTS[arm], storage_mode="idax", build_id=build,
                guest_kernel_sha256=guest, images=["one"], conversion_env=env, binaries={build: {}})
    manifest = dict(build_id=build, artifacts=dict(server=dict(sha256=binary), kernel=dict(sha256=guest)))
    return spec, manifest


def test_normalize_only_switches_and_build_bound_kernel():
    source = recipe(*spec("S", "ref", "kernel"))
    data, manifest = spec("C", "new", "other")
    assert source == recipe(data, manifest)
    assert source != recipe(*spec("C", "new", "other", "other-server"))
    assert source != recipe(dict(data, images=["two"]), manifest)
    assert source != recipe(dict(data, conversion_env=dict(data["conversion_env"], EXTRA="on")), manifest)
    with pytest.raises(ValueError, match="unexpected arm"):
        recipe(dict(data, backend=BRANCH_VARIANTS["S"]), manifest)
    with pytest.raises(ValueError, match="foreign build"):
        recipe(dict(data, guest_kernel_sha256="stale"), manifest)


def prepared(root, linked=None, shared_metadata=False):
    root.mkdir()
    files = []
    for name in ("base.data", "config.json"):
        dest = root / name
        if linked and (name == "base.data" or shared_metadata):
            os.link(Path(linked["root"]) / name, dest)
        else:
            dest.write_text("{}")
        dest.chmod(0o444)
        st = dest.stat()
        files.append(dict(path=name, device=st.st_dev, inode=st.st_ino, size=st.st_size,
                          mtime_ns=st.st_mtime_ns, metadata=name.endswith(".json")))
    return dict(root=str(root), files=files, preparation_cgroup=root.name)


def test_payload_requires_identical_inodes_and_private_metadata(tmp_path):
    source = prepared(tmp_path / "S")
    dest = prepared(tmp_path / "C", source)
    pair(source, dest)
    with pytest.raises(ValueError, match="different image"):
        pair(source, prepared(tmp_path / "copy"))
    with pytest.raises(ValueError, match="shared mutable"):
        pair(source, prepared(tmp_path / "linked", source, shared_metadata=True))
    with pytest.raises(ValueError, match="reused preparation"):
        pair(source, dict(dest, preparation_cgroup=source["preparation_cgroup"]))
    (tmp_path / "C" / "base.data").chmod(0o644)
    with pytest.raises(ValueError, match="modified or writable"):
        inventory(source)


def test_catalog_path_rebase_requires_real_input_identity(tmp_path):
    source = prepared(tmp_path / "S")
    catalog = tmp_path / "S/native-cache/catalog.json"
    catalog.parent.mkdir()
    row = source["files"][0]
    fields = [row[k] for k in ("device", "inode", "size", "mtime_ns")]
    layer = dict(path=str(tmp_path / "S/base.data"), identity=fields)
    entry = dict(root="/alias/config.json", key=dict(files=[layer]))
    source["runtime_alias"] = "/alias"
    name = "native-cache/catalog.json"
    catalog.write_text(json.dumps([entry]))
    normalized, = normalized_metadata(source, [name])[name]
    assert normalized == dict(root="config.json", key=dict(files=[dict(path="base.data")]))
    fields[1] += 1
    catalog.write_text(json.dumps([entry]))
    with pytest.raises(ValueError, match="catalog identity"):
        normalized_metadata(source, [name])


def test_flush_and_cleanup_must_belong_to_this_service(tmp_path):
    root = tmp_path / "C"
    backend = BRANCH_VARIANTS["C"]
    row = prepared(root)
    cleanup = dict(credentials_removed=True, errors=[], mounts=[], processes=[])
    flush = dict(boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                 backend=backend, build_id="new", scope="preparation", vmm_cache="Writeback",
                 host_queue="write back", guest_queue="write back", flush_delta=1,
                 synced=["upper.data", "upper.index"])
    target = dict(expected_prepared=row, backend=backend, build_id="new")

    def receipt(audit):
        (root / "prepared.json").write_text(json.dumps(dict(row, flush_audits=[audit], cleanup=cleanup)))
        (root / "flush-audits.json").write_text(json.dumps([audit]))
        (root / "preparation-cleanup.json").write_text(json.dumps(cleanup))

    receipt(flush)
    verify(target)
    for bad in [dict(backend=BRANCH_VARIANTS["S"]), dict(build_id="ref"), dict(boot_id="stale"),
                dict(flush_delta=0)]:
        receipt(dict(flush, **bad))
        with pytest.raises(ValueError, match="independent FLUSH"):
            verify(target)
    cleanup["errors"].append("unfinished")
    receipt(flush)
    with pytest.raises(ValueError, match="unverified preparation"):
        verify(target)
