"""Check trace timing and denominators without launching a sandbox."""
import pytest

from trace_opportunities import OUTPUT, analyze, analyze_group, render, rows


def trace(*commands):
    return [
        dict(step_id=i, command=cmd, tool="bash", cwd="/work", expected_exit_code=0)
        for i, cmd in enumerate(commands, 1)
    ]


def test_candidate_uses_separate_steps_and_consumer_is_excluded():
    result = analyze(trace("npm ci", "ls", "npx gulp unittestcli", "npx gulp unittestcli"))
    assert result["pairs"] == "1>3,4:dependency:/work/node_modules"
    assert result["after_2"] == result["at_half"] == result["repeated"] == 1
    assert result["non_script_both_zero"] == 1
    short = analyze(trace("npm ci", "npx gulp unittestcli"))
    assert short["after_2"] == "" and short["at_half"] == 1
    same = analyze(trace("npm ci && npx gulp unittestcli"))
    assert same["paired"] == 0 and same["at_half"] == ""


def test_late_build_and_failed_consumer():
    steps = trace("ls", "ls", "cmake --build build", "ls", "./build/test/unittest",
                  "./build/test/unittest --list-reporters")
    steps[-1]["expected_exit_code"] = 4
    steps[-2]["expected_exit_code"] = None
    result = analyze(steps)
    assert result["pairs"] == "3>5:build:/work/build"
    assert result["non_script_at_half"] == 1 and result["non_script_after_2"] == 0
    assert result["both_zero"] == result["repeated"] == 0
    steps[2]["expected_exit_code"] = 1
    assert analyze(steps)["paired"] == 0


@pytest.mark.parametrize("replacement", ["rm -rf /work/tmp", "sed -i s/a/b/ tmp/app.py",
                                         "ln -sf other.py tmp/app.py", "echo x >> tmp/app.py"])
def test_invalidation(replacement):
    result = analyze(trace("cat > tmp/app.py <<'PY'\npass\nPY", replacement, "python tmp/app.py"))
    assert result["paired"] == 0


def test_new_write_starts_new_window():
    result = analyze(trace("echo pass > app.py", "python app.py", "echo pass > app.py",
                           "python app.py"))
    assert result["pairs"] == "1>2:script:/work/app.py|3>4:script:/work/app.py"
    assert result["repeated"] == result["at_half"] == result["non_script"] == 0


def test_python_literal_read_requires_execution():
    download = "curl -o train.parquet https://example.invalid/train"
    body = "df = pd.read_parquet('train.parquet')\nPY"
    result = analyze(trace(download, "cat > run.py <<'PY'\n" + body, "python - <<'PY'\n" + body))
    assert result["pairs"] == "1>3:data:/work/train.parquet"
    assert not analyze(trace(download, "python -c 'df = pd.read_parquet(path)'"))["paired"]


def test_non_command_steps_count_toward_positions():
    steps = trace("unused", "python3 /work/foo.py", "unused")
    steps[0] = dict(tool="write_file", path="/work/foo.py", step_id=1)
    steps[-1] = dict(tool="tool_call", step_id=3)
    result = analyze(steps)
    assert result["paired"] == 1 and result["commands"] == 1
    assert result["after_2"] == result["both_zero"] == 0
    assert result["unknown_exit"] == 2


def test_reproducible_public_and_legacy_census():
    records = list(rows())
    assert len({r["task_id"] for r in records}) == 19
    assert len({(r["task_id"], r["source"]) for r in records}) == 38
    assert sum("rollout_id" in r and r["source"] == "public" for r in records) == 199
    assert sum("rollout_id" in r and r["source"] == "legacy" for r in records) == 21
    assert all("steps" not in r for r in records if r["task_id"] == "SQLite_494")
    assert render(records) == OUTPUT.read_bytes()


@pytest.mark.parametrize("barrier", [
    dict(tool="tool_call", arguments={}),
    dict(tool="bash", command="  "),
    dict(tool="bash", command="echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"),
    dict(tool="terminal_input", arguments={"keystrokes": ""}),
])
def test_opaque_actions_never_create_a_prefix_or_divergence(barrier):
    a = trace("pwd", "missing", "ls")
    a[1] = dict(step_id=2, **barrier)
    b = [*a[:2], dict(a[2], command="whoami")]
    c = trace("pwd", "ls", "whoami")
    assert all(not row["max_prefix"] for row in analyze_group(dict(a=a, b=b, c=c)))


def test_a_strict_prefix_or_identical_path_is_no_divergence():
    paths = dict(a=trace("ls"), b=trace("ls", "pwd"), c=trace("ls", "pwd"))
    assert all(not row["max_prefix"] for row in analyze_group(paths))


def test_prefix_match_uses_all_forks_and_ignores_observation_metadata():
    a = trace("npm ci", "npx gulp test", "pwd")
    b = trace("npm ci", "npx gulp unittestcli")
    c = trace("npm ci", "npx gulp test", "ls")
    b[0].update(source_turn_index=99, expected_exit_code=None)
    result = list(analyze_group(dict(a=a, b=b, c=c)))[0]
    assert result["prefix_peers"] == "1:b|2:c"
    assert result["max_prefix"] == 2
    assert result["prefix_pair"] == result["prefix_non_script"] == result["prefix_both"] == 1
    assert result["prefix_evidence"] == "1:b:both:1>2:dependency:/work/node_modules"


def test_two_sides_must_use_the_same_producer_path():
    prefix = "echo ok > a.py && echo ok > b.py"
    traces = dict(a=trace(prefix, "python a.py"), b=trace(prefix, "python b.py"))
    for row in analyze_group(traces):
        assert row["prefix_pair"] == row["prefix_producer"] == 1
        assert row["prefix_non_script"] == row["prefix_both"] == row["prefix_both_with_cp"] == 0


def test_copy_source_is_separate_from_original_metrics():
    a = trace("head -5 data > tiny.csv", "cp tiny.csv first.csv")
    b = trace("head -5 data > tiny.csv", "cp tiny.csv second.csv")
    for row in analyze_group(dict(a=a, b=b)):
        assert row["prefix_pair"] == row["paired"] == row["prefix_both"] == 0
        assert row["prefix_both_with_cp"] == 1
        assert "both+cp:1>2:file:/work/tiny.csv" in row["prefix_evidence"]
