"""Keep the single engineering comparison separate from both predecessor modes."""
import asyncio
import csv
import json
from types import SimpleNamespace

import pytest

from evaluation.workloads.common.contracts import private_input, task_spec
from evaluation.workloads.runner.backends import BATCHED_REPORT_BUILD, STATIC
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.runner.vm.host_source import check_clear
def test_clear_requires_explicit_bpo_on_batched_guest():
    target = dict(backend=STATIC, optimization_build=BATCHED_REPORT_BUILD, ram_lower="buffered", guest_expedited=True)
    with pytest.raises(ValueError):
        check_clear(target, {"clear_cache": "Y"})
    check_clear(target, {"clear_cache": "Y"}, bpo=True)


@pytest.mark.parametrize("task, size, error", [
    ("tokens", 1, "wrong BPO comparison build"),
    ("c4", 3, "wrong rollout guest or build"),
])
def test_unscoped_designed_inventory_admission(tmp_path, monkeypatch, task, size, error):
    from evaluation.workloads.runner import run
    from evaluation.workloads.runner.backends import CLEAR_BUILD

    graph = dict(task=task, strategy="rollout-bpo", schedule=run.flash.DESIGNED)
    monkeypatch.setattr(run, "read_graph", lambda _: graph)
    monkeypatch.setattr(run, "approved_rollout", lambda *a, **k: [None] * size)
    monkeypatch.setattr(run, "replay_profile", lambda args, target: target)
    target = tmp_path / "target.json"
    # Stop the historical clear path at guest validation, before VM setup.
    target.write_bytes(canonical(dict(optimization_build=CLEAR_BUILD, replay_vcpus=1,
                                      replay_guest_mib=4096, guest_expedited=False)))
    args = SimpleNamespace(replay=tmp_path / "frozen" / (task + "-rollout-bpo.json"), task=task,
                           target=target, arm="S", cap=12, clear_cache=False, audit_release=False)
    with pytest.raises(ValueError, match=error):
        asyncio.run(run.execute(args))


@pytest.mark.parametrize("failed_upload", [False, True])
def test_verify_upload_preserves_io_and_dispatch_order(tmp_path, monkeypatch, failed_upload):
    from evaluation.workloads.common import contracts
    from evaluation.workloads.common.sampling import flash
    from evaluation.workloads.runner.engine import PathRun

    monkeypatch.setattr(contracts, "private_input", lambda *_: tmp_path / "verifier")
    clock = [10]

    async def upload(action, *_):
        assert action == "upload"
        clock[0] += 5
        if failed_upload:
            raise OSError("upload failed")
        # A different VM can start a shell command while this upload is pending.
        with pytest.raises(OSError, match="shell"):
            await peer.exec("pwd")

    async def interrupted(*_):
        raise OSError("shell interrupted")

    backend = SimpleNamespace(command=upload, exec=interrupted, root_io=lambda _: dict(write_sectors=clock[0]))
    graph = dict(task="fasttext", strategy="rollout-bpo", protocol=flash.PROTOCOL, schedule=flash.DESIGNED,
                 limits=dict(feedback_policy=dict(capture_bytes=24576)))
    engine = SimpleNamespace(rows=[], graph=graph, probe=None, replay=False, out=tmp_path,
                             backend=backend, now=lambda: clock[0])
    branch, peer = [PathRun(engine, dict(id=name, parent=None, ops=[])) for name in ("first", "peer")]
    branch.sid, peer.sid = "vm1", "vm2"
    journal = tmp_path / "dispatch.jsonl"
    with pytest.raises(OSError, match="upload" if failed_upload else "shell"):
        asyncio.run(branch.exec("verify", kind="VERIFY"))
    row = engine.rows[-1]
    assert row["kind"] == "VERIFY" and row["start_ns"] == 10
    if failed_upload:
        assert "before" not in row and not journal.exists()
    else:
        assert row["before"] == dict(write_sectors=10)
        assert row["verifier_sha256"] == task_spec("fasttext")["private"][1]
        sent = [json.loads(line) for line in journal.read_bytes().splitlines()]
        assert [d["event"] for d in sent] == [e["event_id"] for e in engine.rows]
        assert [d["branch"] for d in sent] == ["peer", "first"]


@pytest.mark.parametrize("count", [0, 1])
def test_failed_screen_before_first_tool_or_during_timeout(tmp_path, monkeypatch, count):
    from evaluation.workloads.common.graphs import bpo_screen, sampling

    entry = dict(scope="fasttext-bpo", graph="fasttext-rollout-bpo")
    audit = dict(manifest=[dict(status="failed")], failures=[dict(attempt=1, completed_tools=count)], failed_paths=[])
    monkeypatch.setattr(bpo_screen, "check_registration", lambda *a, **k: [entry])
    monkeypatch.setattr(sampling, "tables", lambda *a, **k: audit)
    if count:
        folder = tmp_path / "upstream/failed/fasttext-rollout-bpo-1"
        folder.mkdir(parents=True)
        request = dict(event="e0", branch="natural", kind="TOOL", command="inspect")
        event = dict(event_id="e0", branch_id="natural", kind="TOOL", exit_code=124, feedback_id="a"*64,
                     start_ns=1, before=dict(diskseq=1, read_sectors=0, write_sectors=0),
                     after=dict(diskseq=1, read_sectors=5, write_sectors=3))
        (folder / "dispatch.jsonl").write_bytes(canonical(request) + b"\n")
        (folder / "failed-events.json").write_bytes(canonical([event]))
    out = tmp_path / "report"
    bpo_screen.failed(tmp_path, out)
    with (out / "failures.csv").open() as stream:
        failure, = csv.DictReader(stream)
        assert int(failure["completed_tools"]) == count
    if count:
        with (out / "tools.csv").open() as stream:
            tool, = csv.DictReader(stream)
            assert tool["status"] == "124" and tool["seconds"] == "" and tool["read_sectors"] == "5"
    else:
        assert not (out / "tools.csv").exists()


@pytest.mark.parametrize("task", ["fasttext"])
def test_missing_or_replaced_private_assets_fail_closed(tmp_path, task):
    spec = task_spec(task)
    name, digest = spec["private"]
    assert name not in spec["prompt"] and digest in spec["verify"]
    with pytest.raises(FileNotFoundError):
        private_input(tmp_path, task)
    (tmp_path / "verifier").mkdir()
    (tmp_path / "verifier" / name).write_bytes(b"untrusted")
    with pytest.raises(ValueError, match="verifier"):
        private_input(tmp_path, task)


def test_screen_separates_rebuild_verification_and_zero_tool_child():
    from evaluation.workloads.common.graphs.bpo_screen import summarize

    def path(name, parent, n):
        tools = [dict(kind="TOOL", expected=name, command="pwd", feedback=dict(exit_code=0)) for _ in range(n)]
        return dict(id=name, parent=parent, ops=tools + [dict(kind="WAIT"), dict(kind="VERIFY")])

    def event(branch, start, end, kind="TOOL"):
        return dict(branch_id=branch, event_id=branch, kind=kind, feedback_id=branch, exit_code=0,
                    start_ns=start, end_ns=end, elapsed_ns=end-start,
                    before=dict(diskseq=1, read_sectors=0, write_sectors=0),
                    after=dict(diskseq=1, read_sectors=2048, write_sectors=512))

    graph = dict(strategy="rollout-bpo", scores={}, waves=[
        dict(paths=[path("trunk0", None, 1)]),
        dict(paths=[path("b0p" + str(i), "trunk0", n) for i, n in enumerate([1, 1, 1, 0])])])
    rows, steps, overlap = summarize(graph, dict(events=[
        event("trunk0", 0, 10), event("b0p0", 15, 25), event("b0p1", 20, 30),
        event("b0p2", 25, 32), event("b0p3", 15, 32, "VERIFY")]))
    assert [s["cumulative"] for s in steps] == [1, 2, 2, 2]
    assert [r["seconds"] for r in overlap] == [7e-9, 10e-9, 0, 0]
    assert rows[-1]["tools"] == 0 and rows[-1]["verify"] == rows[-1]["cumulative"] == 1
    assert rows[0]["read_mib"] == 1 and rows[0]["write_mib"] == 0.25
    with pytest.raises(ValueError):
        summarize(graph, dict(events=[event("trunk0", 0, 10)]))


def test_cython_probe_embedded_in_the_guest_command_compiles():
    import ast
    import shlex
    from evaluation.workloads.runner.events import identity
    from evaluation.workloads.tasks.cython.contract import FAILED_CONTRACT, PROBE

    spec = task_spec("cython")
    assert identity(task_spec("cython", legacy_probe=True)) == FAILED_CONTRACT != identity(spec)
    program = shlex.split(spec["verify"][:-1])[-1]
    probe, = [n.value.value for n in ast.walk(ast.parse(program)) if isinstance(n, ast.Assign)
              and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "probe"]
    assert probe == PROBE
    compile(probe, "<cython-probe>", "exec")


def test_pdf_only_repairs_a_regular_empty_hosts_file(tmp_path):
    import subprocess
    from evaluation.workloads.tasks.pdf import loopback

    graph = dict(task="pdf", digest=loopback.GRAPH, digests_only=True)
    assert loopback.applies(graph)
    assert not loopback.applies(dict(graph, digest="0"*64))
    assert not loopback.applies(dict(graph, digests_only=False))
    hosts = tmp_path / "hosts"
    script = loopback.INSTALL.replace("/etc/hosts", "./hosts")

    def install():
        return subprocess.run(["bash", "-c", script], cwd=tmp_path).returncode

    assert install()
    hosts.touch()
    assert not install()
    original = hosts.read_bytes()
    assert original == b"127.0.0.1 localhost\n::1 localhost\n"
    assert install() and hosts.read_bytes() == original
    hosts.unlink()
    empty = tmp_path / "other"
    empty.touch()
    hosts.symlink_to(empty)
    assert install() and not empty.read_bytes()


def test_cython_function_identity_and_hidden_stream(tmp_path, monkeypatch):
    from evaluation.workloads.common.replay.replay import compare_operation
    from evaluation.workloads.runner.vm.guest_shell import Capture
    from evaluation.workloads.tasks.cython import functions as fn

    source = dict(task="cython", digest=fn.GRAPH, digests_only=True,
                  limits=dict(feedback_policy=dict(capture_bytes=fn.LIMIT)))
    names = ("networkx_graph", "is_planar")

    def display(ids):
        return "".join(f"<function {name} at {value}>\n" for name, value in zip(names, ids))

    values = [f"0x{i:012x}" for i in (1, 2)]
    new = [f"0x{i:012x}" for i in (3, 4)]
    prefix = "x" * (fn.FULL - len(display(values)))
    stream = Capture(fn.LIMIT, digest=True)
    stream.append((prefix + display(values)).encode())
    base = dict(stderr="", stderr_truncated=False, exit_code=0, timed_out=False)
    expected = identity(dict(base, **stream.fields("stdout")))
    op = dict(kind="TOOL", status=0, command="inspect", expected=expected)
    monkeypatch.setattr(fn, "LONG", expected)
    refs = {expected: dict(command=identity(op["command"]), values=values)}
    monkeypatch.setattr(fn, "DIGEST", identity(refs))
    path = tmp_path / "functions.json"
    path.write_bytes(canonical(refs) + b"\n")
    reader = dict(reader=fn.READER, runtime=fn.load(tmp_path, source))
    view = dict(base, stdout=prefix + display(new), stdout_truncated=False)
    assert compare_operation(source, op, view, **reader) == (identity(view), expected, None)
    pos = len(prefix) // 2
    for invalid in (dict(view, stdout=prefix + display(new[:1] * 2)),
                    dict(view, stdout=view["stdout"].replace("is_planar", "is_sphere")),
                    dict(view, stdout=prefix[:pos] + "y" + prefix[pos + 1:] + display(new)),
                    dict(view, stdout_truncated=True), dict(view, exit_code=1)):
        assert compare_operation(source, op, invalid, **reader)[2]
    assert compare_operation(source, dict(op, command="other"), view, **reader)[2]
    assert compare_operation(dict(source, digest="other"), op, view, **reader)[2]
    path.write_bytes(b"{}\n")
    with pytest.raises(ValueError):
        fn.load(tmp_path, source)


def test_bpo_sampling_status_is_private_and_cannot_change_replay():
    from evaluation.workloads.common.graphs.rollout_inventory import edited_tool, sampling_view
    from evaluation.workloads.tasks.cython import functions

    branch = dict(id="b1p0", ops=[{}, {}, dict(status=0)])
    graph = dict(task="cython", digest=functions.REVISED, waves=[dict(paths=[{}, {}, branch])],
                 tool_edit=dict(source=functions.GRAPH, branch="b1p0", tool=3, original=dict(status=141)))
    view = sampling_view(graph)
    assert "tool_edit" not in view and view["waves"][-1]["paths"][2]["ops"][2]["status"] == 141
    assert edited_tool(graph)["status"] == 0
    for delta in (dict(digest="other"), dict(task="maven"), dict(tool_edit=dict(graph["tool_edit"], tool=4))):
        with pytest.raises(ValueError):
            sampling_view(dict(graph, **delta))


def test_cython_grep_must_repeat_the_actual_pytest_summary(monkeypatch):
    from evaluation.workloads.tasks.cython import functions as fn

    def report(time):
        return dict(stdout=f"2:18 passed in {time}s\nlog\n18 passed in {time}s\n", stdout_truncated=False)
    expected = identity(report("1.02"))
    monkeypatch.setattr(fn, "SUMMARY", expected)
    monkeypatch.setattr(fn, "COMMAND", identity("grep"))
    op = dict(kind="TOOL", command="grep", expected=expected)
    observed = report("0.93")
    assert fn.test_log(op, observed) == report("1.02")
    for before, after in (("2:", "3:"), ("18 passed", "17 passed"), ("log", "err"), ("0.93", "0.99")):
        with pytest.raises(ValueError):
            fn.test_log(op, dict(observed, stdout=observed["stdout"].replace(before, after, 1)))
