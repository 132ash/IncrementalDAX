"""Local contract tests. Exercise the boundary evidence with real persistent Bash."""
import asyncio
import json
import time

import pytest

from evaluation.rollout.events import feedback, identity, observation, wait_components
from evaluation.rollout.history import choose_reference, history_key, reusable_turns
from evaluation.rollout.vm.guest_shell import PersistentBash
from live_sample_rollouts import main
from model_client import Provider, initial_messages, provider_config, ROOT
from sampling import budgets


@pytest.fixture
def shell(tmp_path):
    session = PersistentBash(str(tmp_path), dict(PATH="/usr/bin:/bin", LC_ALL="C"))

    def turn(*commands):
        events = [dict(kind="MODEL_WAIT")]
        for cmd in commands:
            result = session.run(cmd, 3, 4096)
            events.append(dict(kind="TOOL", payload=dict(command=cmd, timeout=3, expected=observation(result),
                                                         feedback_id=identity(feedback(result)))))
        events.append(dict(kind="TURN_END", payload=dict(continuable=True)))
        return events

    try:
        yield turn
    finally:
        session.close()


def test_uses_multiple_subtrees_and_keeps_whole_turns(shell):
    shared = shell("pwd", "ls")
    paths = {}
    previous = []
    for i, steps in enumerate((["echo A", "echo B", "echo C"], ["echo D", "echo E"],
                               ["echo A", "echo B", "echo C"], [])):
        ref, opening = choose_reference(paths, previous)
        previous.append(ref)
        assert ref["prefix_sha256"] == identity(opening)
        if i:
            assert opening[0] == ["pwd", "ls"]
        paths[str(i)] = [shared] + [shell(cmd) for cmd in steps]
    assert [(r["source_branch_id"], r["turns"]) for r in previous] == [
        (None, 0), ("0", 1), ("0", 4), ("1", 3)]
    assert opening == [["pwd", "ls"], ["echo D"], ["echo E"]]


def test_state_drift_and_unsafe_or_partial_turn_end_sharing(shell):
    start = shell("echo start")
    shell("mkdir branch && cd branch")
    assert history_key(start) != history_key(shell("echo start"))
    for event in (shell("false"), shell("echo ok", "sleep 0"), shell("echo test > file"),
                  shell("head -c 8192 /dev/zero"), shell("sleep 1 &")):
        assert history_key(event) is None
        assert reusable_turns(start + event + start) == [start]
    assert choose_reference({"a": []}, [])[0]["turns"] == 0


def test_local_binary_discovery_is_not_a_network_request(shell):
    probe = shell("pwd; command -v curl || true")
    assert history_key(probe) is not None
    assert history_key(probe) != history_key(shell("pwd"))
    assert history_key(shell("command -v curl || true; curl --version || true")) is None


def test_python_comparisons_keep_original_bytes_and_distinguish_redirects(shell):
    a = shell("python3 - <<'PY'\nprint(7 > 3)\nPY")
    b = shell("python3 - <<'PY'\nprint(7 > 2)\nPY")
    assert history_key(a, "subtrees-v1") is None
    assert history_key(a) is not None and history_key(a) != history_key(b)
    assert history_key(shell("python3 - <<'PY'\nprint(7 > 2)\nPY\necho test > out")) is None
    assert history_key(shell("python3 - <<'PY'\nopen('out','w').write('x')\nPY")) is None


def test_fourth_path_changes_source_when_two_subtrees_have_the_same_opening(shell):
    prefix = [shell("pwd")]
    longer = [*prefix, shell("ls"), shell("echo explore")]
    paths = {"r1": prefix, "r2": longer, "r3": longer}
    previous = [dict(turns=i, source_branch_id=s) for i, s in ((0, None), (1, "r1"), (3, "r2"))]
    ref, _ = choose_reference(paths, previous)
    assert (ref["source_branch_id"], ref["turns"]) == ("r3", 2)


def test_task_local_guide_has_no_static_opening_or_other_conversation(capsys):
    args = ["--task", "pydata__xarray-6992", "--campaign-id", "dynamic", "--group-size", "4",
            "--history-guide", "--dry-run"]
    assert main(args) == 0
    guide = json.loads(capsys.readouterr().out)["guide"]
    assert guide["mode"] == "history" and "prefix" not in guide
    first = initial_messages("original question", guide=guide)
    steps = [["pwd"], ["ls", "python - <<'PY'\nprint(1)\nPY"]]
    later = initial_messages("original question", guide=guide, opening=steps)
    assert len(first) == len(later) == 2 and first[1] == later[1]
    assert "pwd" not in first[0]["content"]
    assert [json.loads(s) for s in later[0]["content"].splitlines()[-2:]] == steps
    with pytest.raises(SystemExit):
        main([*args, "--strategy", "bpo", "--branch-turn", "2"])


@pytest.mark.parametrize("capped", [True, False])
def test_epcc_unanswered_request_keeps_attempts_without_executing_tools(capped):
    async def unavailable(payload):
        raise TimeoutError("sensitive-request-text")

    cfg = provider_config(ROOT / "profiles/v2/epcc.json")
    api = Provider(cfg, budgets("cold-grpo", dict(max_total_tokens=1000000 if capped else None)),
                   transport=unavailable, sleep=lambda _: asyncio.sleep(0))
    decision = asyncio.run(api.decide([], "timeout", time.monotonic_ns))
    wait_components(decision.metadata)
    attempts = decision.metadata["attempts"]
    assert len(attempts) == (1 if capped else 1 + cfg["max_retries"])
    assert all(a["usage_unknown"] and a["error_type"] == "TimeoutError" for a in attempts)
    assert "sensitive-request-text" not in str(attempts)
    assert api.indeterminate and not decision.calls
