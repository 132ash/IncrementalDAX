"""Check that the formal batch, cold roots and suffixes agree on the guest contract."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from evaluation.workloads.common.sampling import flash
from evaluation.workloads.common.graphs import rollout_inventory as inventory
from evaluation.workloads.runner.engine import LIMIT, PathRun
from evaluation.workloads.runner.events import identity
from evaluation.workloads.runner.metrics import _rollout_barriers
from evaluation.workloads.runner.vm.guest_shell import Capture
from evaluation.workloads.common.replay import replay
from evaluation.workloads.tests.fixtures import operation, response


def registered():
    # The historical JVM references and space sidecars belong to this schedule.
    return inventory.registration(pilot="maven", batch_id="a" * 32, schedule=flash.MAVEN_SCHEDULE)


def test_historical_maven_stays_offline(tmp_path):
    prior = inventory.registration(pilot="maven", batch_id="a" * 32, schedule=None)
    assert len(prior) == len(registered()) == 3
    assert all("schedule" not in row and row["limits"]["feedback_policy"] == replay.policy() for row in prior)
    for rows in (prior, registered()):
        (tmp_path / inventory.FLASH_REGISTRATION).write_text(json.dumps(rows))
        assert inventory.check_registration(tmp_path) == rows
        with pytest.raises(ValueError, match="historical rollout schedule is offline only"):
            inventory.check_registration(tmp_path, online=True)
    for pilot in ("maven-fork", "c4-fork"):
        assert not any("schedule" in row for row in inventory.registration(pilot=pilot, batch_id="b" * 32))
    for pilot in ("maven", "c4", None):
        assert all(row["schedule"] == flash.SHARED_SCHEDULE
                   for row in inventory.registration(pilot=pilot, batch_id="b" * 32))


@pytest.mark.parametrize("suffix", [False, True])
def test_cold_environment_and_stream_limit(tmp_path, suffix):
    source = registered()[0]
    g = dict(strategy="rollout-single", source=source) if suffix else source
    original = dict(env=dict(KEEP="1"))
    requests = []
    async def create(work):
        requests.append(work)
        return "sid"

    value = response("x" * (LIMIT + 1))
    async def execute(sid, step):
        assert sid == "sid" and step["output_limit"] == flash.MAVEN_CAPTURE
        assert step["guard"] and step["digest"]
        return value

    backend = SimpleNamespace(create=create, exec=execute, session=SimpleNamespace(target={}),
                              sandbox_ids={"sid": "root"}, root_io=lambda _: {})
    engine = SimpleNamespace(rows=[], now=lambda: 0, replay=True, backend=backend, graph=g, probe=None,
                             work=original, switches={}, out=tmp_path,
                             checks=SimpleNamespace(visit=lambda *a, **kw: None))
    path = PathRun(engine, dict(id="n0", parent=None, ops=[]))
    asyncio.run(path.start())
    asyncio.run(path.operation(operation(g, value)))
    env = source["limits"]["shell_env"]
    assert requests == [dict(shell_limit=8192, env=dict(env, KEEP="1", RES_OPTIONS="attempts:0"))]
    assert original == {"env": {"KEEP": "1"}}
    assert engine.rows[0]["shell_env_id"] == identity(env) and engine.rows[0]["shell_limit"] == 8192
    source["limits"]["process_limit"] += 1
    with pytest.raises(ValueError, match="process defaults"):
        asyncio.run(path.start())
    assert len(requests) == 1


def test_maven_capture_is_bound_and_keeps_digest_on_overflow():
    g = registered()[0]
    assert g["limits"]["visible_bytes"] == 12288
    long = response("x" * 60000)
    replay.check_capture(long, schedule=g["schedule"])
    with pytest.raises(ValueError, match="stream digest or length"):
        replay.check_capture(long)
    def capture(byte):
        c = Capture(flash.MAVEN_CAPTURE, digest=True)
        for data in (b"x" * (flash.MAVEN_CAPTURE // 2), byte, b"y" * (flash.MAVEN_CAPTURE // 2)):
            c.append(data)
        return response(**c.fields("stdout"))
    v, other = capture(b"1"), capture(b"2")
    assert v["stdout"] == other["stdout"]
    assert replay.compare_operation(g, operation(g, v), other)[-1] == "feedback"
    g["limits"]["feedback_policy"]["capture_bytes"] = LIMIT
    with pytest.raises(ValueError, match="different feedback"):
        replay.comparison(g, long)


def test_generation_closes_only_after_all_observations_and_verdicts():
    g = dict(strategy="rollout-patr", schedule=flash.MAVEN_SCHEDULE,
             waves=[dict(paths=[dict(id="a"), dict(id="b")])])
    def event(name, kind, start, end):
        return dict(branch_id=name, kind=kind, start_ns=start, end_ns=end)
    rows = [event("a", "TOOL", 0, 7), event("b", "START", 0, 3),
            event("b", "VERIFY", 7, 9), event("a", "SNAPSHOT", 9, 11)]
    _rollout_barriers(g, rows)
    for change in (event("b", "SCORE", 6, 7), event("b", "ARTIFACT", 3, 5), event("b", "RETIRE", 8, 9)):
        with pytest.raises(ValueError, match="PaTR"):
            _rollout_barriers(g, rows + [change])


def test_numbered_log_keeps_offsets_and_reuses_only_maven_summaries():
    raw = registered()[0]
    g = dict(raw, presentation=replay.maven_presentation())
    line = "17:[INFO] module ..... SUCCESS [  1.203 s]\n"
    data = line + "18:[INFO] Total time:  9.111 s\n19:[INFO] Finished at: 2026-11-11T10:11:12Z\n"
    text = data.replace("1.203", "8.201").replace("9.111", "9.222").replace("10:11", "10:22")
    assert replay.comparison(raw, response(data))[1] == []
    op = operation(g, response(data))
    assert op["replay_rules"] == ["stdout/maven-summary"]
    assert replay.compare_operation(g, op, response(text))[-1] is None
    context = operation(g, response(data.replace("18:", "18-")))
    assert replay.compare_operation(g, context, response(text.replace("18:", "18-")))[-1] is None
    for key, val in (("17:", "2:"), ("18:", "18-"), ("SUCCESS", "FAILURE"), ("module", "module-x"),
                     ("[INFO]", "[ERROR]"), ("19:", ""), ("9.222 s", "9 s")):
        assert replay.compare_operation(g, op, response(text.replace(key, val)))[-1]
    for changed in (text + line, "".join(reversed(text.splitlines(keepends=True)))):
        assert replay.compare_operation(g, op, response(changed))[-1]
    assert replay.compare_operation(g, operation(g, response(data), kind="VERIFY"), response(text))[-1]
    trace = dict(raw, waves=[dict(paths=[dict(id="t0", ops=[dict(op, feedback=response(data))])])])
    assert list(replay.preflight(trace)) == [dict(branch="t0", operation=1,
            rules="stdout/maven-summary", review="numbered-info")]
    g["presentation"]["patterns_sha256"] = "0" * 64
    assert replay.compare_operation(g, op, response(text))[-1] == "capture"


def test_pipe_encoded_log_is_not_an_arbitrary_delimited_message():
    g = dict(registered()[0], presentation=replay.maven_presentation())
    line = "2026-01-01T00:00:00.123Z main DEBUG Took 0.124444 seconds to load 2 plugins from "
    log = line + "jdk.internal.loader.ClassLoaders$AppClassLoader@ae17"
    body = "mode exit=0 stdout=" + log + "|result|" + log + "| stderr="
    op = operation(g, response(body))
    assert op["replay_rules"] == ["stdout/log4j-instance", "stdout/log4j-time"]
    changed = body.replace("00:00:00", "00:01:00").replace("0.124444", "0.998877").replace("ae17", "baa7")
    assert replay.compare_operation(g, op, response(changed))[-1] is None
    for a, b in (("mode", "MODE"), ("exit=0", "exit=1"), ("load 2", "load 3"), ("baa7", "fd56"),
                 ("| stderr=", " stderr="), ("|result", "||result"), ("|result", "|error")):
        assert replay.compare_operation(g, op, response(changed.replace(a, b, 1)))[-1]
    assert replay.comparison(g, response("plain|" + log + "|"))[1] == []


def test_labelled_stream_keeps_the_complete_error_and_folding():
    g = dict(registered()[0], presentation=replay.maven_presentation())
    value = "INFO_stdout=2026-12-01T00:00:01.123456789Z main ERROR failed to find a " + chr(92) + "\nprovider.$\n"
    changed = value.replace("00:00:01", "21:12:09")
    op = operation(g, response(value))
    assert op["replay_rules"] == ["stdout/log4j-time"]
    assert replay.compare_operation(g, op, response(changed))[-1] is None
    for a, b in (("INFO_", ""), ("stdout", "stderr"), ("ERROR", "WARN"), ("provider.", "class."), ("$", "")):
        assert replay.compare_operation(g, op, response(changed.replace(a, b)))[-1]
    assert replay.comparison(g, response("data=" + value))[1] == []


@pytest.mark.parametrize("head,tail", [
    ("[INFO] Total time:  ", ""), ("37:[INFO] reactor ........ SUCCESS [ ", "]"),
    ("19-[INFO] reactor ........ FAILURE [", "]")])
def test_minutes_use_registered_summary_on_replay_only(head, tail):
    g = dict(registered()[0], presentation=replay.maven_presentation())
    a = response(head + "59.914 s" + tail)
    b = response(head + "01:00 min" + tail)
    op = operation(g, a)
    assert replay.compare_operation(g, op, b)[-1]
    raw, compared, reason = replay.compare_operation(g, op, b, reader=replay.MAVEN_UNITS)
    assert raw == identity(b) and compared == op["replay_expected"] and reason is None
    for invalid in ("00:60 min", "01:60 min", "61.7 min", "01:02 min extra"):
        assert replay.compare_operation(g, op, response(head + invalid + tail), reader=replay.MAVEN_UNITS)[-1]
    assert replay.compare_operation(g, operation(g, a, kind="VERIFY"), b, reader=replay.MAVEN_UNITS)[-1]


def test_jvm_aliases_and_state_stay_bound():
    g = registered()[0]
    line = "ctx=125679\nlmctx=125679\nsame=true\nctx.state=STARTED\n"
    op = dict(operation(g, response(line)),
              command="System.identityHashCode(ctx); System.identityHashCode(lmctx); ctx == lmctx")
    options = dict(reader=replay.MAVEN_UNITS, runtime={"references": {op["expected"]: ["125679"] * 2}})
    v = response(line.replace("125679", "6789"))
    assert replay.compare_operation(g, op, v, **options) == (identity(v), op["expected"], None)
    assert replay.compare_operation(g, op, v)[-1]
    for a, b in (("6789", "124"), ("same=true", "same=false"), ("STARTED", "OFF")):
        assert replay.compare_operation(g, op, dict(v, stdout=v["stdout"].replace(a, b, 1)), **options)[-1]
    for changed in (dict(command="echo test"), dict(kind="ARTIFACT"), dict(kind="VERIFY")):
        assert replay.compare_operation(g, dict(op, **changed), v, **options)[-1]


def test_jvm_context_name_tracks_its_reported_classloader():
    from evaluation.workloads.tasks.maven import jvm
    prefix = "2026-12-02T01:02:03.123Z main DEBUG "
    text = (prefix + "Starting LoggerContext[name=abcdef01, org.apache.logging.log4j.core.LoggerContext@ab1]...\n"
            + prefix + "from jdk.internal.loader.ClassLoaders$AppClassLoader@abcdef01\n")
    g = registered()[0]
    op = operation(g, response(text))
    slots = jvm._slots(op, response(text))
    assert [text[a:b] for a, b in slots] == ["abcdef01"] * 2
    options = dict(reader=replay.MAVEN_UNITS,
                   runtime={"references": {op["expected"]: ["abcdef01", "abcdef01"]}})
    assert replay.compare_operation(g, op, response(text.replace("abcdef01", "bec011ab")), **options)[-1] is None
    for old, new in (("abcdef01", "bec011ab"), ("Starting", "Stopping"), ("name=", "id=")):
        assert replay.compare_operation(g, op, response(text.replace(old, new, 1)), **options)[-1]


def test_debug_byte_count_requires_exact_visible_delta_once():
    g = registered()[0]
    line = ("2026-12-02T01:02:03.123Z main DEBUG Stopped "
            "org.apache.logging.log4j.core.config.DefaultConfiguration@abcdef1 OK\n")
    text = "exit=0 stdout=6489 stderr=0\n7:" + line + "--- last 30 lines ---\n" + line * 5
    op = dict(operation(g, response(text)),
              command="wc -c < smoke-work/debug-right.out\ntail -30 smoke-work/debug-right.out")
    options = dict(reader=replay.MAVEN_UNITS, runtime={"references": {op["expected"]: ["abcdef1"] * 6}})
    updated = text.replace("abcdef1", "abcdef12").replace("6489", "6494")
    assert replay.compare_operation(g, op, response(updated), **options)[-1] is None
    for a, b in (("6494", "6495"), ("6494", "6489"), ("OK", "NO"), ("abcdef12", "abcdef13")):
        assert replay.compare_operation(g, op, response(updated.replace(a, b, 1)), **options)[-1]
    assert replay.compare_operation(g, dict(op, command="wc -c < data"), response(updated), **options)[-1]


def test_log4j_resource_name_requires_a_matching_loader_and_context():
    from evaluation.workloads.tasks.maven import jvm
    g = registered()[0]
    prefix = "2026-12-02T01:02:03.123Z main "
    lookup = prefix + "TRACE Trying to find [log4j2-testabcdef12.xml] using ClassLoader.getSystemResource().\n"
    text = (prefix + "DEBUG Starting LoggerContext[name=abcdef12, org.apache.logging.log4j.core.LoggerContext@af1]\n"
            + prefix + "DEBUG loader jdk.internal.loader.ClassLoaders$AppClassLoader@abcdef12\n" + lookup)
    op = operation(g, response(text))
    assert not jvm._slots(op, response(lookup))
    options = dict(reader=replay.MAVEN_UNITS, runtime={"references": {op["expected"]: ["abcdef12"] * 3}})
    actual = text.replace("abcdef12", "45678abc")
    assert replay.compare_operation(g, op, response(actual), **options)[-1] is None
    for a, b in (("45678abc.xml", "abc123de.xml"), (".xml", ".yml"), ("-test", "-prod")):
        assert replay.compare_operation(g, op, response(actual.replace(a, b)), **options)[-1]
    text += "logger=Example:ERROR in abcdef12 class=class org.apache.logging.log4j.core.Logger\n"
    op = dict(operation(g, response(text)),
              command='System.err.println("logger=" + logger + " class=" + logger.getClass());')
    options["runtime"] = {"references": {op["expected"]: ["abcdef12"] * 4}}
    actual = text.replace("abcdef12", "45678abc")
    assert replay.compare_operation(g, op, response(actual), **options)[-1] is None
    for a, b in (("in 45678abc", "in 12345678"), ("ERROR", "DEBUG"), ("Example", "Changed")):
        assert replay.compare_operation(g, op, response(actual.replace(a, b)), **options)[-1]


def test_patr_df_requires_three_equal_readings_and_statvfs(tmp_path):
    from evaluation.workloads.tasks.maven import space
    text = "--- disk space ---\n" + "/ 82000\n" * 3 + "Mounted Available\nfiles=5\n"
    g = dict(registered()[2], digest="d" * 64)
    op = dict(operation(g, response(text)), command=space._QUERY)
    g.update(waves=[dict(paths=[dict(ops=[op])])])
    file = tmp_path / "space.json"
    space.compile_space(file, g, {op["expected"]: response(text)})
    reader = dict(digest="e" * 64, references={})
    space.attach(reader, g, file)
    opts = dict(runtime=reader, reader=replay.MAVEN_UNITS)
    data = text.replace("82000", "81964")
    raw, checked, error = replay.compare_operation(g, op, response(data), guest=81964, **opts)
    assert not error and raw == identity(response(data)) and checked == op["expected"]
    for changed, witness in ((data, None), (data, 81963), (data.replace("81964", "81963", 1), 81964),
                             (data.replace("81964", "81919"), 81919), (data.replace("files=5", "", 1), 81964)):
        assert replay.compare_operation(g, op, response(changed), guest=witness, **opts)[-1]
    with pytest.raises(ValueError):
        space.attach(reader, dict(g, digest="a" * 64), file)
