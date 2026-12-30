"""Capture policy validation and safe cleanup of disposable layers."""
import pytest
from evaluation.workloads.runner.audit import retire
from evaluation.workloads.runner.policy import COMPACT
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, get_profile
from evaluation.workloads.runner.vm.target import validate_profile


def test_compact_is_scoped_to_the_current_active_handoff_build():
    target = dict(fair=True, branching_zero=True, optimization_build="opt19-next", capture_options=COMPACT)
    profile = get_profile(BRANCH_VARIANTS["C"], fair=True)
    profile["env"].update(COMPACT)
    validate_profile(profile, target)
    for override in (dict(fair=False), dict(capture_options={"IDAX_INCREMENTAL_DAX": "off"})):
        with pytest.raises(ValueError):
            validate_profile(profile, dict(target, **override))
    with pytest.raises(ValueError):
        validate_profile(get_profile(BRANCH_VARIANTS["M"], fair=True), target)


def test_retire_scopes_disposable_links(tmp_path):
    run = tmp_path / "runtime/idax-demand" / ("a" * 16)
    folder = run / "service/snapshot-store/repository/managed-layers"
    folder.mkdir(parents=True)
    commit = folder / ("sha256_" + "d" * 64 + ".overlaybd.commit")
    source = tmp_path / "prepared"
    source.write_bytes(b"pinned")
    commit.hardlink_to(source)
    other = folder / ("sha256_" + "1" * 64 + ".overlaybd.commit")
    other.symlink_to(source)
    r = dict(runtime=str(run), backend="idax-demand", status="PASS", service_cleanup={"verified": False})
    retire(tmp_path, r)
    assert commit.is_file()
    r["service_cleanup"]["verified"] = True
    with pytest.raises(ValueError):
        retire(tmp_path / "different", r)
    retire(tmp_path, r)
    assert not commit.exists() and other.is_symlink() and source.read_bytes() == b"pinned"
