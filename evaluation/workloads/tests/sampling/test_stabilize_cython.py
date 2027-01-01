"""The reviewed Cython edits affect presentation, not the logged builds."""
import subprocess

import pytest

from evaluation.workloads.tasks.cython.stabilize import edit


def shell(cmd, cwd):
    return subprocess.run(["bash", "--noprofile", "--norc", "-o", "pipefail", "-c", cmd],
                          cwd=cwd, capture_output=True, text=True)


def test_system_and_cached_wheel(tmp_path):
    assert edit(5, "uname -a; false") == "uname -smo; false"
    log = tmp_path / "saved.log"
    prefix = "  Created wheel for planarity: filename=planarity-1.0.0-cp313-cp313-linux_x86_64.whl "
    line = prefix + "size=123 sha256=" + "a"*64 + "\n"
    other = line.replace("planarity", "different") + line.replace(" Created", " WARNING: Created")
    log.write_text(line + other)
    display = edit(15, "tail -7 /app/logs/pip-deps.log; exit 9")
    result = shell(display.replace("/app/logs/pip-deps.log", log.name), tmp_path)
    assert result.returncode == 9
    assert result.stdout == prefix + "size=<build> sha256=<build>\n" + other
    assert log.read_text() == line + other


def test_long_log_preserves_lines_paths_and_failures(tmp_path):
    (tmp_path / "pyknotid").mkdir()
    (tmp_path / "pyknotid" / "input.c").write_text("12345")
    path = "/tmp/pip-pip-egg-info-a1b2_c3d/pyknotid.egg-info"
    log = tmp_path / "test.log"
    log.write_text(path + "/PKG-INFO\n" + path.replace("pyknotid", "other") + "\n"
                   + "warning\n"*158 + "beyond limit\n")
    view = "cat test.log | sed -n '1,160p'"
    cmd = edit(20, f"ls -la pyknotid/input.c\n{view}\n{view}")
    result = shell(cmd, tmp_path)
    assert result.returncode == 0
    assert " 5 <mtime> pyknotid/input.c" in result.stdout
    assert result.stdout.count("<tmp>/pyknotid.egg-info/PKG-INFO") == 2
    assert result.stdout.count("a1b2_c3d/other.egg-info") == 2
    assert result.stdout.count("warning\n") == 316
    assert "beyond limit" not in result.stdout
    assert shell(cmd.replace("test.log", "missing.log"), tmp_path).returncode != 0


def test_python_lookup_preserves_name_and_missing_attribute(capsys):
    probe = """import inspect, types
def example(): pass
planarity = types.SimpleNamespace(fn=example, version=7)
for key in ['fn', 'version', 'absent']:
    print(key, getattr(planarity, key, '<none>'))
"""
    exec(edit(28, probe), {})
    assert capsys.readouterr().out == "fn <function example>\nversion 7\nabsent <none>\n"


@pytest.mark.parametrize("index", [5, 15, 20, 28])
def test_changed_reader_is_rejected(index):
    with pytest.raises(ValueError):
        edit(index, "echo unexpected")
    assert edit(26, "pytest -q") == "pytest -q"
