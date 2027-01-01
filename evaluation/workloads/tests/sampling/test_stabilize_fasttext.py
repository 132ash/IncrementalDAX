"""Synthetic display probes. No dataset, fastText binary or model required."""

import subprocess

import pytest

from evaluation.workloads.tasks.fasttext.stabilize import edit


def shell(command, directory):
    return subprocess.run(["bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command],
                          cwd=directory, capture_output=True)


def test_inspection_retains_schema_and_capacity(tmp_path):
    (tmp_path / "data").touch()
    listing = shell(edit(1, "ls -la . && df -h /app").replace(" /app", " ."), tmp_path)
    assert listing.returncode == 0 and b"<mtime> data" in listing.stdout and b"available >= 3 GiB:" in listing.stdout
    schema = shell(edit(2, """echo '<pyarrow._parquet.ParquetSchema object at 0xabcd>'
echo 'id: 0xabcd'
exit 9"""), tmp_path)
    assert schema.returncode == 9
    assert schema.stdout == b"<pyarrow._parquet.ParquetSchema object at <address>>\nid: 0xabcd\n"
    (tmp_path / "memory").write_bytes(b"MemTotal:  4034000 kB\nMemFree:  70 kB\nMemAvailable: 120 kB\n"
                                      b"Buffers:  17 kB\nCached: 98 kB\nmore\n")
    display = edit(3, "cat /proc/meminfo | head -5").replace("/proc/meminfo", "memory")
    result = shell(display, tmp_path)
    assert result.stdout == (b"MemTotal: 4 GiB\nMemFree: <live> kB\nMemAvailable: <live> kB\n"
                             b"Buffers: <live> kB\nCached: <live> kB\n")


@pytest.mark.parametrize("index", [4, 7, 8, 11, 13, 14])
def test_failure_keeps_diagnostics_and_status(tmp_path, index):
    command = """echo 'score 345'
cat >&2 <<'ERR'
/bin/bash: line 7:   345 Floating point exceptiontrainer
/bin/bash: line 8:  1234 Aborted                 checker
       1235 Done                    | display
warning: 345
ERR
exit 134"""
    if index == 14:
        command = r"tr '\r' '\n' < /dev/null | grep ok | tail -n 2" + "\n" + command
    result = shell(edit(index, command), tmp_path)
    assert result.returncode == 134
    assert result.stdout == b"score 345\n"
    assert result.stderr == (b"/bin/bash: line 7: <pid> Floating point exceptiontrainer\n"
                             b"/bin/bash: line 8: <pid> Aborted                 checker\n"
                             b" <pid> Done                    | display\nwarning: 345\n")


@pytest.mark.parametrize("index", [5, 8, 10, 11, 13, 14, 15, 16])
def test_progress_redraws_do_not_displace_results(tmp_path, index):
    log = tmp_path / "train.log"
    raw = (b"count 765\n\rProgress:  18.0% words/sec/thread: 123 lr:  0.004 avg.loss:  0.900 ETA:   0h 0m 1s"
           b"\rProgress: 100.0% words/sec/thread: 765 lr:  0.000 avg.loss:  0.765 ETA:   0h 0m 0s\n")
    log.write_bytes(raw)
    split = index in (10, 14, 16)
    reader = r"tr '\r' '\n' < train.log | grep -E 'count|Progress' | tail -n 2" if split else "cat train.log"
    result = shell(edit(index, "set -u\n" + reader), tmp_path)
    assert result.returncode == 0 and not result.stderr
    assert result.stdout == (b"count 765\n" + (b"" if split else b"\r")
                             + b"Progress: 100.0% words/sec/thread: <rate> lr:  0.000 avg.loss:  0.765 ETA: <eta>\n")
    assert log.read_bytes() == raw


def test_unreviewed_readers():
    for index in (1, 3, 10, 14, 16):
        with pytest.raises(ValueError):
            edit(index, "echo changed")
    for index in (6, 9, 12, 17):
        assert edit(index, "echo unchanged") == "echo unchanged"


def test_final_selection_checks_live_disk_capacity(tmp_path):
    from evaluation.workloads.tasks.fasttext.stabilize import fit_edit
    diagnostic = r"""df -B1 --output=avail,used /app | awk 'NR==2 {printf "avail_bytes=%d avail_GiB=%.2f used_GiB=%.2f\n",$1,$1/1073741824,$2/1073741824}'"""
    command = fit_edit(17, diagnostic + "\necho finished")
    for capacity, used, result in [(4294967296, 1073741824, b"1"), (4294967295, 1073741823, b"0")]:
        report = shell(f"df() {{ echo header; echo {capacity} {used}; }}\n" + command, tmp_path)
        assert report.returncode == 0
        assert report.stdout == b"available >= 4 GiB: " + result + b" used >= 1 GiB: " + result + b"\nfinished\n"
    assert fit_edit(16, diagnostic) == diagnostic
    with pytest.raises(ValueError):
        fit_edit(17, "echo no-space-check")


def test_only_reviewed_quantization_logs_can_change_width(monkeypatch):
    from evaluation.workloads.tasks.fasttext import log_sizes
    from evaluation.workloads.runner.events import identity
    text = "".join(f"{v:10} {k}\n" for k, v in log_sizes.SIZES.items()) + " 150438013 full_a.bin\n"
    view = dict(stdout=text, stdout_truncated=False, exit_code=0)
    monkeypatch.setattr(log_sizes, "FEEDBACK", identity(view))
    assert log_sizes.restore(dict(view, stdout=text.replace("240 qtoy_q", "239 qtoy_q"))) == view
    for changed in (text.replace("240 qtoy_q", "238 qtoy_q"), text.replace("013", "014"),
                    text.replace("toyq.log", "other.log"), text + text):
        with pytest.raises(ValueError):
            log_sizes.restore(dict(view, stdout=changed))


@pytest.mark.parametrize("field,original,changed", [
    ("stdout", "\rProgress: 100.0% words/sec/thread: 2548872 lr:  0.0 avg.loss:  0.868137", "2548872"),
    ("stderr", "/bin/bash: line 94:   616 Aborted                 fasttext quantize", "616"),
])
def test_training_display_preserves_the_original_observation(monkeypatch, field, original, changed):
    from evaluation.workloads.tasks.fasttext import training
    from evaluation.workloads.runner.events import identity

    raw = {field: original, "exit_code": 134 if field == "stderr" else 0}
    proof = identity(raw)
    key = "ABORT" if field == "stderr" else "SUMMARY"
    monkeypatch.setattr(training, key, proof)
    monkeypatch.setattr(training, "COMMANDS", {proof: identity("command")})
    op = dict(kind="TOOL", command="command", expected=proof)
    graph = dict(continued_from=training.GRAPH, strategy="rollout-patr", task="fasttext")
    assert training.selected(graph, op)
    assert not training.selected(graph, dict(op, command="other"))
    assert not training.selected(dict(graph, continued_from="other"), op)
    new = dict(raw, **{field: original.replace(changed, "8001")})
    assert training.restore(op, new) == raw and new != raw
    for different in (dict(new, exit_code=1), dict(new, **{field: new[field] + "!"})):
        with pytest.raises(ValueError):
            training.restore(op, different)
