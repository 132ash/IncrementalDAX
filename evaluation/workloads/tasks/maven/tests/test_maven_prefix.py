"""Checks for lifting shared Maven extraction out of a compound shell command."""
import pytest

from evaluation.workloads.tasks.maven import maven_prefix as prefix
from evaluation.workloads.tests.fixtures import graph, operation, response


def route(root="/opt/test-jdk", *, strip=False, env=False):
    dest = root if strip else root + "/17.0.1-zulu"
    java = ('export JAVA_HOME=' + dest + ' && "$JAVA_HOME/bin/java" -version' if env else
            dest + "/bin/java -version")
    jdk = "tar -xf /opt/offline-cache/java-17.0.1-zulu.tar -C " + root
    if strip:
        jdk += " --strip-components=1"
    body = " && ".join((f"mkdir -p {root} /root/.m2", jdk, prefix._REPO, java))
    return [dict(command="pwd", role="inspect", kind="TOOL"),
            dict(command=body, role="prepare", kind="TOOL"),
            dict(command="mvn -o -pl log4j-api,log4j-core -am package", role="attempt", kind="TOOL"),
            dict(command="sha256sum smoke.sh", kind="ARTIFACT"),
            dict(command="check", kind="VERIFY")]


def test_only_identical_extraction_is_shared():
    source = route()
    cut, commands = prefix._split(source)
    assert source == route() and cut == 1
    assert "m2-repo.tar" in commands[0] and "jdk" not in commands[0]
    assert "pom.xml" in commands[1] and "m2-repo" not in commands[2] and "tar -xf" not in commands[3] and "java -version" in commands[3]
    assert commands[4:] == [o["command"] for o in source[2:]]
    assert commands[:3] == prefix._split(route(env=True))[1][:3]
    for other in (route(strip=True), route("/opt/tools/jdk")):
        _, changed = prefix._split(other)
        assert commands[0] == changed[0] and commands[2] != changed[2]


@pytest.mark.parametrize("old,new", [
    ("m2-repo.tar", "other.tar"), ("-C /root/.m2", "-C /root/.m2-private"),
    (" -C /opt/test-jdk", " -C /opt/../other"), ("java -version", "java -jar smoke.jar"),
    ("17.0.1-zulu.tar", "17.0.2-zulu.tar"),
])
def test_unrecognized_preparation_is_rejected(old, new):
    ops = route()
    ops[1]["command"] = ops[1]["command"].replace(old, new)
    with pytest.raises(ValueError):
        prefix._split(ops)


def test_control_cannot_hide_a_failure_or_replace_a_verdict():
    g = graph("maven")
    boot = prefix._success("a" * 64)
    failure = response("expected failure", exit_code=127, subshell=True)
    ok = response("ok")
    ops = [operation(g, failure), operation(g, ok, kind="VERIFY")]
    for index, view in enumerate((boot, boot, boot, failure, ok)):
        prefix._check(g, ops, 0, index, view)
        with pytest.raises(ValueError):
            prefix._check(g, ops, 0, index, dict(view, stdout="unexpected"))
    with pytest.raises(ValueError):
        prefix._check(g, ops, 0, 3, dict(failure, exit_code=0))


def test_rewrite_preserves_bash_error_coordinates_without_extra_calls():
    import shlex
    import subprocess

    def diagnostics(commands):
        # Match the two transport lines per dispatch, using only local builtin
        # no-ops and a missing executable to observe actual Bash coordinates.
        script = "umask 022\n" + "".join(
            "builtin eval -- " + shlex.quote(s) + "\nbuiltin printf ''\n" for s in commands)
        return subprocess.run(["/bin/bash", "--norc"], text=True, input=script, capture_output=True).stderr

    original = route()
    original[0]["command"] = ":\n" * 12 + ":"
    old = [original[0]["command"], ":\nmissing_1", "missing_2"]
    _, new = prefix._split(original)
    aligned = [":"] * 3 + ["\n" * (len(new[3]) - len(new[3].lstrip("\n"))) + old[1], old[2]]
    assert len(new) == 7 and diagnostics(old) == diagnostics(aligned)


def test_keep_removed_git_index_check_only_on_affected_paths():
    ops = route()
    ops[0]["command"] = "pwd; git status --short | sed -n '1p'"
    assert prefix._split(ops)[1][3].startswith("git status --short && ")
    ops[0]["command"] = "echo 'git status --short'"
    assert "git status" not in prefix._split(ops)[1][3]


def test_hex_dump_proves_both_representations_and_original_error_bytes():
    from evaluation.workloads.common.replay.replay import compare_operation

    def observed(stamp):
        line = stamp + " main ERROR important\n"
        return response("--- run stdout ---\n" + line + "--- run stderr ---\n--- stdout bytes ---\n"
                        + prefix._hex(line))
    first, second = "2026-12-29T12:13:14.123456789Z", "2026-12-30T01:02:03.987654321Z"
    old, new = observed(first), observed(second)
    g = graph("maven")
    op = dict(operation(g, old), command="od -An -t x1 result")
    proof = prefix._with_proof(op, {op["expected"]: first})
    assert compare_operation(g, op, new)[-1] == "feedback"
    assert compare_operation(g, proof, new)[-1] == "capture"
    controlled = dict(g, control=dict(profile=prefix.PROFILE))
    assert compare_operation(controlled, proof, new)[-1] is None
    assert compare_operation(dict(source=controlled), proof, new)[-1] is None
    for a, b in (("important", "changed"), (second, first), (" 32", " 22"), (" 0a", " 00")):
        altered = dict(new, stdout=new["stdout"].replace(a, b, 1))
        assert compare_operation(controlled, proof, altered)[-1]
    for change in (dict(stderr="error"), dict(exit_code=1), dict(stdout_truncated=True)):
        assert compare_operation(controlled, proof, dict(new, **change))[-1]


def test_only_generated_jar_entry_minutes_can_move():
    from evaluation.workloads.common.replay.replay import compare_operation

    g = graph("maven")
    stamp = "2026-12-01 01:07"
    header = "JAR_API_EXIT=0 JAR_CORE_EXIT=0\nOK" + prefix._NEW_JARS
    body = "   432  " + stamp + "   META-INF/foo\n   122  " + stamp + "   org/apache/logging/Test.class\n"
    view = response(header + body)
    op = dict(operation(g, view), command="echo JAR_RELEVANT_ENTRIES; unzip -l generated.jar")
    checked = prefix._with_proof(op, {op["expected"]: [stamp, stamp]})
    new = response(header + body.replace(stamp, "2026-12-08 19:58"))
    controlled = dict(g, control=dict(profile=prefix.PROFILE))
    checked.update(replay_expected=op["expected"], replay_rules=[prefix.JAR_RULE])
    assert compare_operation(controlled, checked, new)[-1] is None
    assert compare_operation(g, op, new)[-1] == "feedback"
    for a, b in (("432", "123"), ("Test", "Bug"), ("OK", "NO"), ("META-INF/", "OTHER/")):
        assert compare_operation(controlled, checked, dict(new, stdout=new["stdout"].replace(a, b)))[-1]
    assert compare_operation(controlled, checked, response(header + body + body))[-1]
