"""Exercise Xarray's guest setup in a temporary checkout with a local editable package."""
from pathlib import Path
import subprocess
import venv

import pytest

from common import ROOT
from task_inputs import admit, isolate_checkout


@pytest.fixture
def xarray_guest(tmp_path):
    task = admit(ROOT / "tasks/pydata__xarray-6992", "branch-uniform")["manifest"]
    execution = task["execution"]
    clean, check, git_step = execution["bootstrap"]
    assert git_step == isolate_checkout("/testbed", task["base_commit"])
    assert execution["env"]["PYTHONHASHSEED"] == "0"

    root = tmp_path / "miniconda3"
    prefix = root / "envs/testbed"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(prefix)
    packages, = prefix.glob("lib/python*/site-packages")
    (packages / "pytest.py").touch()
    checkout = tmp_path / "checkout"
    (checkout / "xarray").mkdir(parents=True)
    (checkout / "xarray/__init__.py").touch()
    (packages / "editable.pth").write_text(str(checkout) + "\n")

    def run(script):
        # Replace the checkout path before expanding the Conda prefix, which
        # itself ends in /testbed. Never execute against a host package cache.
        script = script.replace("/testbed/xarray", str(checkout / "xarray"))
        script = script.replace("/opt/miniconda3", str(root))
        assert "/opt/miniconda3" not in script
        env = dict(execution["env"], PATH=execution["env"]["PATH"].replace("/opt/miniconda3", str(root)))
        return subprocess.run(["bash", "--noprofile", "--norc", "-c", script], env=env,
                              cwd=tmp_path, capture_output=True, text=True, timeout=15)

    return root / "pkgs", packages, run, clean, check


def test_guest_selects_testbed_and_removes_only_cached_xarray(xarray_guest):
    cache, packages, run, clean, check = xarray_guest
    name = "xarray-2024.10.0-pyhd8ed1ab_0"
    (cache / name).mkdir(parents=True)
    (cache / name / "dataset.py").write_text("future version")
    for archive in (name + ".conda", name + ".tar.bz2"):
        (cache / archive).touch()
    for keep in ("numpy-1.23.0", "xarray-plugin-1.0"):
        (cache / keep).touch()
    assert run(clean).returncode == 0
    assert sorted(p.name for p in cache.iterdir()) == ["numpy-1.23.0", "xarray-plugin-1.0"]
    assert run(clean).returncode == 0
    assert run(check).returncode == 0
    # Neither bootstrap strict mode nor a login shell should be needed by a tool.
    result = run("python -B -c 'import sys, xarray, pytest; print(sys.prefix)'")
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()) == cache.parent / "envs/testbed"
    (packages / "pytest.py").unlink()
    assert run(check).returncode != 0
    (packages / "pytest.py").touch()
    (packages / "xarray.py").touch()
    assert run(check).returncode != 0


def test_cache_symlink_does_not_remove_unrelated_files(xarray_guest):
    cache, packages, run, clean, _ = xarray_guest
    cache.symlink_to(packages, target_is_directory=True)
    unrelated = packages / "xarray-2024.10.0.conda"
    unrelated.touch()
    assert run(clean).returncode != 0
    assert unrelated.exists()
