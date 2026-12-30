"""Offline checks for the opt-in C4 engineering comparisons."""
from hashlib import sha256

import pytest

from evaluation.workloads.common.sampling.flash import PROTOCOL
from evaluation.workloads.runner.backends import BRANCH_VARIANTS
from evaluation.workloads.runner.events import identity
from evaluation.workloads.common.replay import replay


A, S = BRANCH_VARIANTS["A"], BRANCH_VARIANTS["S"]
PID = "f /run/agentenv-runsv.pid\n"
LOG = "f /run/idax-helper.log\n"
TOKEN = "b" * 32
MARKER = f"f /.ablation-cow-{TOKEN}\n"
GRAPH = dict(task="c4", protocol=PROTOCOL, scope="c4-fork", guest_profile=replay.GUEST_FILES,
             limits=dict(feedback_policy=replay.policy()))
DIAGNOSTICS = dict(GRAPH, guest_profile=replay.TOOL_DIAGNOSTICS)


def inventory(token, service):
    return dict(exit_code=0, timed_out=False, stdout_truncated=False, stderr_truncated=False,
                stdout=f"begin\nd /etc\nd /run\nd /var\nf /.ablation-cow-{token}\n{service}f /app/data\nend\n",
                stderr="", shell_state_id="c" * 64)


@pytest.fixture
def op():
    sample = inventory("a" * 32, PID)
    compared = replay.guest_inventory(sample, A, "a" * 32)
    assert sample == inventory("a" * 32, PID)
    assert compared["comparison_rules"] == [replay.GUEST_RULE]
    return dict(kind="TOOL", status=0, expected=identity(sample), replay_expected=identity(compared),
                replay_rules=[replay.GUEST_RULE])


@pytest.mark.parametrize("kind,sid", [("START", "vm"), ("FORK", "child")])
def test_guest_evidence_selects_one_matching_start_and_root(kind, sid):
    root = dict(sandbox_id="vm", isolation=dict(token=TOKEN))
    other = dict(sandbox_id="other", isolation=dict(token="d" * 32))
    event = dict(kind="TOOL", group_id=1, branch_id="path", sandbox_id=sid)
    start = dict(event, kind=kind, guest_config_id=identity(root))
    mismatched = [dict(start, group_id=2), dict(start, branch_id="sibling"), dict(start, sandbox_id="other")]
    result = dict(backend=S, events=[*mismatched, start, event], guest_capabilities=[other, root])
    assert replay.guest_evidence(result, event) == (S, TOKEN)
    for events in (mismatched, [event], [start, start]):
        with pytest.raises(ValueError):
            replay.guest_evidence(dict(result, events=events), event)
    for roots in ([other], [root, root]):
        with pytest.raises(ValueError):
            replay.guest_evidence(dict(result, guest_capabilities=roots), event)


def test_backend_and_guest_must_be_bound_to_the_receipt(op):
    view = inventory(TOKEN, LOG)
    guest = (S, TOKEN)
    assert replay.compare_operation(GRAPH, op, view, guest=guest) == (identity(view), op["replay_expected"], None)
    assert identity(view) != op["expected"]
    for bad in ((S, "d" * 32), (A, TOKEN), ("S", TOKEN), ("A", TOKEN)):
        assert replay.compare_operation(GRAPH, op, view, guest=bad)[-1] == "guest_inventory"
    assert replay.guest_inventory(inventory(TOKEN, PID), S, TOKEN) is None
    assert replay.compare_operation(GRAPH, op, view)[-1] == "guest_evidence"
    assert replay.compare_operation({}, op, view, guest=guest)[-1] == "guest_evidence"


@pytest.mark.parametrize("before,after", [
    (LOG, "f /run/other.log\n"), (LOG, LOG + PID), (LOG, LOG * 2), (MARKER, MARKER * 2),
    (MARKER, ""), (LOG, ""), ("d /etc\n", ""), (MARKER + LOG, LOG + MARKER),
    ("f /app/data", "f /app/different"), ("begin", "before"), ("end", "end\nextra"),
])
def test_only_two_verified_entries_can_change(op, before, after):
    view = inventory(TOKEN, LOG)
    view["stdout"] = view["stdout"].replace(before, after)
    assert replay.compare_operation(GRAPH, op, view, guest=(S, TOKEN))[-1] in ("guest_inventory", "feedback")


def test_no_fallback_to_partial_or_failed_inventory(op):
    view = inventory(TOKEN, LOG)
    for change in (dict(stdout_truncated=True), dict(stdout_sha256="0" * 64), dict(exit_code=1)):
        assert replay.guest_inventory(dict(view, **change), S, TOKEN) is None
    assert replay.compare_operation(GRAPH, op, dict(view, stderr="changed"), guest=(S, TOKEN))[-1] == "feedback"
    assert replay.guest_inventory(inventory("bad", LOG), S, "bad") is None


def output(text):
    return dict(stdout=text, stderr="", stdout_truncated=False, stderr_truncated=False,
                timed_out=False, exit_code=0, shell_state_id="e" * 64)


@pytest.mark.parametrize("codec", ["level", "zlib", "bz2", "lzma"])
def test_rate_only_changes_measured_speed(codec):
    if codec == "level":
        text = "level 1 comp 123 ratio 2.34 speed_MBps 12.3\n"
        repeat = text.replace("12.3", "45.6")
        changed = [("123", "124"), ("2.34", "2.35"), ("level 1", "level 2")]
    else:
        text = f"{codec}-3   out=  250 ratio=1.7890 comp_MBps=  42.58 decomp_MBps= 150.55 ok=True\n"
        repeat = text.replace("42.58", "93.21").replace("150.55", "140.08")
        changed = [("250", "251"), ("1.7890", "1.7889"), ("True", "False"), ("-3", "-4")]
    op = dict(kind="TOOL", command="python3 -c 'import time; start = time.monotonic()'")
    compared, rule = replay.diagnostic(DIAGNOSTICS, op, output(text))
    assert compared is not None and rule == replay.RATE_RULE
    assert replay.diagnostic(DIAGNOSTICS, op, output(repeat)) == (compared, rule)
    for before, after in changed:
        assert before in compared["stdout"]
        assert replay.diagnostic(DIAGNOSTICS, op, output(text.replace(before, after))) != (compared, rule)
    assert replay.diagnostic(DIAGNOSTICS, dict(op, command="cat data"), output(text)) == (None, None)
    frozen = dict(op, expected=identity(output(text)), status=0, replay_rules=[rule], replay_expected=identity(compared))
    assert replay.compare_operation(DIAGNOSTICS, frozen, output(repeat))[-1] is None
    assert replay.compare_operation(GRAPH, frozen, output(repeat))[-1] == "rules"


def test_listing_date_requires_verified_original_filename_bytes():
    create = dict(kind="TOOL", command=r'name = b"sample-\xff-\xfe"')
    inspect = dict(kind="TOOL", command="find /tmp/input -printf '%y %p %s\\n' && ls -l")
    graph = dict(DIAGNOSTICS, waves=[dict(paths=[dict(ops=[create, inspect])])])

    def capture(clock, size=10):
        raw = (b"f /tmp/input/sample-\xff-\xfe 10\n"
               + f"-rw-r--r-- 1 root root {size} Dec 29 {clock} file\n".encode())
        return dict(output(raw.decode(errors="replace")), stdout_sha256=sha256(raw).hexdigest(),
                    stdout_bytes=len(raw))

    view = capture("10:31")
    compared, rule = replay.diagnostic(graph, inspect, view)
    assert compared is not None and rule == replay.BYTE_RULE
    prefix = dict(create, command=r'name = b"sample-\xff"')
    partial = dict(graph, waves=[dict(paths=[dict(ops=[create, prefix, inspect])])])
    assert replay.diagnostic(partial, inspect, view) == (compared, rule)
    assert replay.diagnostic(graph, inspect, capture("10:32")) == (compared, rule)
    assert replay.diagnostic(graph, inspect, capture("10:31", 11)) != (compared, rule)
    assert replay.diagnostic(dict(graph, waves=[]), inspect, view) == (None, None)
    other = dict(create, command=r'name = b"sample-\xfe-\xff"')
    ambiguous = dict(graph, waves=[dict(paths=[dict(ops=[create, other, inspect])])])
    assert replay.diagnostic(ambiguous, inspect, view) == (None, None)
    for change in (dict(stdout_sha256="0" * 64), dict(stdout_bytes=view["stdout_bytes"] + 1),
                   dict(stdout_truncated=True)):
        assert replay.diagnostic(graph, inspect, dict(view, **change)) == (None, None)


def test_limits_and_preflight_identify_freeze_positions():
    text = "pending signals                     (-i) 32001\nmax user processes   (-u) 32001\n"
    limits = dict(kind="TOOL", command="echo flags; ulimit -a", feedback=output(text))
    assert replay.shell_limit(limits) == 32001
    assert replay.shell_limit(dict(limits, command="echo flags")) is None
    assert replay.shell_limit(dict(limits, feedback=output(text.replace("32001", "32000", 1)))) is None
    root = dict(kind="TOOL", command="find /", feedback=inventory(TOKEN, PID))
    timed = dict(kind="TOOL", command="time.monotonic()", feedback=output(
        "level 1 comp 123 ratio 2.34 speed_MBps 12.3\n"))
    ops = [dict(kind="WAIT"), root, limits, dict(kind="WAIT"), timed, dict(kind="ARTIFACT")]
    graph = dict(GRAPH, waves=[dict(paths=[dict(id="trunk0", ops=ops)])])
    before = identity(graph)
    assert [(r["operation"], r["review"]) for r in replay.preflight(graph)] == [
        (1, "guest-inventory"), (2, "guest-limits"), (3, "codec-throughput")]
    assert identity(graph) == before


def test_guest_environment_does_not_allow_changing_the_original_operations():
    from evaluation.workloads.common.graphs.portable import verify_guest_projection
    from evaluation.workloads.runner.engine import graph_id

    op = dict(kind="TOOL", command="find /", expected="0" * 64)
    base = dict(task="c4", waves=[dict(paths=[dict(ops=[op])])])
    graph = dict(base, base_digest=graph_id(base), shell_limit=32001, guest_profile=replay.TOOL_DIAGNOSTICS)
    op.update(replay_expected="1" * 64, replay_rules=[replay.GUEST_RULE])
    verify_guest_projection(graph)
    op["command"] = "echo changed"
    with pytest.raises(ValueError, match="derivation"):
        verify_guest_projection(graph)
