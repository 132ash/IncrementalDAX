"""Exercise the guest-only checkout filter entirely inside disposable Git repositories."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest

from common import ROOT
from task_inputs import admit, isolate_checkout


@pytest.fixture
def checkout():
    with tempfile.TemporaryDirectory(prefix="asb-checkout-", dir="/tmp") as directory:
        home = Path(directory)
        repo = home / "source"
        repo.mkdir()
        env = dict(PATH="/usr/bin:/bin", HOME=directory, TMPDIR=directory,
                   GIT_ALLOW_PROTOCOL="file", GIT_CEILING_DIRECTORIES=directory,
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def run(*args, check=True):
            return subprocess.run(args, cwd=repo, env=env, text=True, capture_output=True,
                                  timeout=15, check=check)

        def git(*args):
            return run("git", *args).stdout.strip()

        def bootstrap(script):
            script = script.replace("/testbed", str(repo))
            assert "/testbed" not in script and f"cd {repo}\n" in script
            return run("bash", "-c", script, check=False)

        git("init", "-q")
        git("config", "user.name", "Offline fixture")
        git("config", "user.email", "fixture@example.test")
        source = repo / "library.py"
        for version in ("initial", "base", "solution"):
            source.write_text(f"version = '{version}'\n")
            git("add", "library.py")
            git("commit", "-q", "-m", version)
        future = git("rev-parse", "HEAD")
        base = git("rev-parse", "HEAD^")
        git("update-ref", "refs/remotes/origin/main", future)
        git("tag", "future-release", future)
        git("checkout", "-q", "--detach", base)
        yield repo, git, bootstrap, base, future


def test_admitted_regression_hides_future_objects_and_preserves_files(checkout):
    repo, git, bootstrap, base, future = checkout
    original = ROOT / "tasks/pydata__xarray-6992"
    task = repo.parent / original.name
    task.mkdir()
    for name in ("manifest.json", "assets.lock.json", "validator.json", "prompt.json"):
        shutil.copyfile(original / name, task / name)
    manifest = json.loads((task / "manifest.json").read_text())
    manifest["base_commit"] = base
    (task / "manifest.json").write_text(json.dumps(manifest))
    contract = admit(task, "cold-grpo")
    steps = contract["manifest"]["execution"]["bootstrap"]
    assert steps == [*manifest["execution"]["bootstrap"], isolate_checkout("/testbed", base)]
    patch = json.loads((task / "validator.json").read_text())["verification"]["test_patch"].strip()
    assert patch in contract["verify"]["command"]
    assert patch not in contract["prompt"] and patch not in "\n".join(steps)

    source = repo / "library.py"
    before = source.stat().st_ino
    blob = git("rev-parse", future + ":library.py")
    assert git("rev-parse", "refs/remotes/origin/main") == future
    assert future in git("reflog", "show", "--format=%H")
    result = bootstrap(steps[-1])
    assert result.returncode == 0, result.stderr
    assert source.stat().st_ino == before and source.read_text() == "version = 'base'\n"
    assert git("status", "--porcelain") == ""
    assert git("rev-list", "--all", "--reflog") == base
    assert git("tag") == "" and git("remote") == ""
    objects = git("cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
    assert base in objects and future not in objects and blob not in objects


@pytest.mark.parametrize("change", ["unstaged", "staged", "wrong-base", "symlink"])
def test_unsafe_checkout_is_rejected_before_replacing_git_metadata(checkout, change):
    repo, git, bootstrap, base, future = checkout
    if change in ("unstaged", "staged"):
        (repo / "library.py").write_text("local edit\n")
        if change == "staged":
            git("add", "library.py")
    if change == "symlink":
        moved = repo.parent / "original-git"
        (repo / ".git").rename(moved)
        (repo / ".git").symlink_to(moved, target_is_directory=True)
    status = git("status", "--porcelain")
    result = bootstrap(isolate_checkout("/testbed", future if change == "wrong-base" else base))
    assert result.returncode != 0
    assert git("status", "--porcelain") == status
    assert git("rev-parse", "HEAD") == base
    assert git("rev-parse", "refs/remotes/origin/main") == future


@pytest.mark.parametrize("cwd,base", [("/", "a" * 40), ("/testbed", "HEAD"), ("/testbed", "a" * 39),
                                      ("/testbed", "a" * 40 + " && echo unsafe"), ("/testbed", None)])
def test_isolation_requires_exact_guest_path_and_commit(cwd, base):
    with pytest.raises(ValueError):
        isolate_checkout(cwd, base)


def test_verifier_uses_locked_tests_and_keeps_model_source(checkout):
    from task_inputs import regression_tests
    repo, git, bootstrap, _, _ = checkout
    tests = repo / "tests"
    tests.mkdir()
    case = tests / "example.py"
    case.write_text("before\n")
    git("add", "tests")
    git("commit", "-qm", "base tests")
    base = git("rev-parse", "HEAD")
    case.write_text("expected\n")
    (tests / "new.py").write_text("added\n")
    git("add", "tests")
    patch = git("diff", "--cached")
    case.write_text("changed by model\n")
    source = repo / "library.py"
    source.write_text("model solution\n")
    git("add", "tests", "library.py")
    index = git("write-tree")
    rule = dict(test_patch=patch, tests="test $(cat tests/example.py) = expected && test $(cat tests/new.py) = added")
    result = bootstrap("cd /testbed\n" + regression_tests(rule, base))
    assert result.returncode == 0, result.stderr
    assert source.read_text() == "model solution\n" and git("write-tree") == index
    assert bootstrap("cd /testbed\n" + regression_tests(rule, "0" * 40)).returncode == 126
    assert bootstrap("cd /testbed\n" + regression_tests(dict(rule, tests="false"), base)).returncode == 1
    with pytest.raises(ValueError):
        regression_tests(dict(rule, test_patch=patch.replace("tests/", "src/")), base)
