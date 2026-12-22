"""Version policies stay tied to C and count only the published inode union."""
import json
from types import SimpleNamespace

import pytest

from evaluation.workloads.runner.backends import IDAX, VERSION_BUILD, get_profile, version_options
from evaluation.workloads.runner.version_usage import VersionUsage
from evaluation.workloads.runner.vm.target import capture_options, resolve_target, validate_profile
from evaluation.workloads.tests.test_entrypoint import cli


def test_version_init_and_scoped_environment(tmp_path):
    root = tmp_path / "versions"
    assert cli(tmp_path, "init", root, "--versions", "force").returncode == 2
    assert cli(tmp_path, "init", root, "--versions", "reuse").returncode == 0
    target = json.loads((root / "target.json").read_bytes())
    assert target["optimization_build"] == VERSION_BUILD
    assert target["version_mode"] == "reuse"
    with pytest.raises(ValueError, match="integrated C"):
        resolve_target("idax-demand", target)
    profile = get_profile(IDAX, fair=True)
    expected = version_options("reuse", trace=False, root=root)
    target.update(capture_options=expected, version_trace=False)
    profile["env"].update(expected)
    validate_profile(profile, target)
    for other in (dict(version_trace=True), dict(version_mode="off"), dict(fair=False),
                  dict(capture_options=dict(expected, IDAX_COMPACT_REUSE_DIR=str(tmp_path)))):
        with pytest.raises(ValueError):
            capture_options(target | other, profile)
    assert version_options("off", trace=True, root=root)["IDAX_BLOCK_DISCARD"] == "off"
    assert "IDAX_BLOCK_DISCARD" not in get_profile(IDAX, fair=True)["env"]


def test_shared_inode_and_last_link(tmp_path):
    probe = VersionUsage()
    engine = SimpleNamespace(backend=SimpleNamespace(session=SimpleNamespace(profile={"env": {}})),
                             handles={}, now=lambda: 1)
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"x"*4096)
    b.hardlink_to(a)
    for path in a, b:
        probe.names[path] = "body", (a.stat().st_dev, a.stat().st_ino)
    probe.before(engine, ())
    a.unlink()
    probe.after(engine)
    for row in probe.waves[0].values():
        assert row["body"] == b.stat().st_blocks * 512 and not row["other_links"]
    b.unlink()
    probe.before(engine, ())
    assert probe.waves[1]["before"]["body"] == 0


def test_reused_ext4_number_requires_distinct_verified_generations():
    from evaluation.workloads.runner.vm.dax_evidence import _check_upper_lifetimes

    def fork(vm, ino, gen):
        return dict(kind="FORK", sandbox_id=vm,
                    dax=dict(active=dict(data=dict(identity=[5, ino]), index=dict(identity=[5, 20]))),
                    upper_versions=dict(data=[5, ino, gen], index=[5, 20, gen]))
    a, b = fork("a", 10, 100), fork("b", 11, 101)
    assert _check_upper_lifetimes([a, b], {}) == 1
    b["upper_versions"]["index"][2] = 100
    with pytest.raises(ValueError, match="shared across VMs"):
        _check_upper_lifetimes([a, b], {})
    b.pop("upper_versions")
    with pytest.raises(ValueError, match="shared across VMs"):
        _check_upper_lifetimes([a, b], {})
    assert _check_upper_lifetimes([a, b], {"a": (0, 3), "b": (3, 5)}) == 0
    a["upper_versions"]["data"][1] = 22
    with pytest.raises(ValueError, match="generation evidence"):
        _check_upper_lifetimes([a, b], {})
