"""Small, synthetic reader fixtures. Never run a captured private command here."""
from collections import Counter
import shutil
import subprocess
import sys

import pytest

from evaluation.workloads.tasks.maven.stabilize import edit as maven
from evaluation.workloads.tasks.pdf.stabilize import edit as pdf
from evaluation.workloads.tasks.pdf import display, jasmine, stabilize
from evaluation.workloads.runner.events import identity


def test_pdf_clock_keeps_package_counts_and_status(monkeypatch):
    original = dict(stdout="added 905 packages in 6s\n", stdout_truncated=False, exit_code=0)
    proof = identity(original)
    monkeypatch.setitem(display.RECORDS, proof, (identity("fixture"), ["6s"]))
    op = dict(expected=proof)
    actual = dict(original, stdout="added 905 packages in 12s\n")
    assert display.restore(op, actual) == original
    for bad in (dict(actual, exit_code=1), dict(actual, stdout_truncated=True),
                dict(actual, stdout="added 904 packages in 12s\n")):
        with pytest.raises(ValueError):
            display.restore(op, bad)


def test_pdf_pending_tail_requires_known_distinct_tests(monkeypatch):
    def output(order, tail):
        names = [f"{124+4*i}:{1+i}) test-{n:02d}" for i, n in enumerate(order)]
        suffix = [f"{176+4*i}:{28+i}) test-{n:02d}" for i, n in enumerate(tail)]
        assertions = [f"{69+6*i}:    Expected value" for i in range(9)]
        return "\n".join(["failure"] * 3 + assertions + names + ["post_fix_unittestcli_exit=0"] + suffix
                         + ["291:1128 specs, 0 failures, 56 pending specs"])

    reference = dict(stdout=output(display.PENDING[:56], display.PENDING[56:]), stdout_truncated=False)
    proof = identity(reference)
    monkeypatch.setitem(display.RECORDS, proof, (identity("fixture"), []))
    text = output(reversed(range(56)), range(29))
    assert display.restore(dict(expected=proof), dict(reference, stdout=text)) == reference
    for bad in (output(range(56), range(28, 57)), output(range(56), [0]*29),
                output(range(1, 57), range(1, 30)), text.replace("28) test-00", "29) test-00"),
                text.replace("0 failures", "1 failure")):
        with pytest.raises(ValueError):
            display.restore(dict(expected=proof), dict(reference, stdout=bad))


def test_pdf_jasmine_failures_keep_detail_and_stack():
    def log(order, frames):
        chunks = [f"{i}) {title}\n  Message:\n    TypeError: missing\n  Stack:\n        at file.js:7"
                  + ("\n" + jasmine.TICK if title in frames else "")
                  for i, title in enumerate(order, 1)]
        return [""] * 88 + "\n\n".join(chunks).split("\n") + ["Pending:"]

    suite = [jasmine.WORKER, *(f"spec {i}" for i in range(11))]
    observed = log(suite, {jasmine.WORKER})
    reference = jasmine.failures(observed)
    assert jasmine.failures(log(reversed(suite), set())) == reference
    assert jasmine.failures(log(suite, {"spec 1"})) != reference
    jasmine.excerpt(observed[88:100], reference)
    observed[90] = "    TypeError: different"
    with pytest.raises(ValueError, match="changed failure"):
        jasmine.excerpt(observed[88:100], reference)
    with pytest.raises(ValueError):
        jasmine.failures(log(suite[:-1], set()))


def run(command, folder):
    return subprocess.run(["bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command],
                          cwd=folder, text=True, capture_output=True, check=False)


def test_maven_warning_order_preserves_diagnostics_and_group_boundaries(tmp_path):
    command = maven(18, "cat fixture.log | sed -n '1,80p'")
    early = "[WARNING] /src/E.java:[1,3] [UnusedMethod] first"
    late = "[WARNING] /src/E.java:[2,9] [UnusedMethod] second"
    other = "[WARNING] /src/E.java:[1,1] [UnusedVariable] local"
    data = [late, early, late, other, late, early, "error", early]
    (tmp_path / "fixture.log").write_text("\n".join(data) + "\n")
    result = run(command, tmp_path)
    assert result.returncode == 0 and not result.stderr
    assert Counter(result.stdout.splitlines()) == Counter(data)
    assert result.stdout.splitlines() == [early, late, late, other, early, late, "error", early]
    (tmp_path / "fixture.log").unlink()
    assert run(command, tmp_path).returncode != 0


def test_maven_preserves_reactor_status_and_ordinary_data(tmp_path):
    command = maven(33, "cat runtime.log | sed -n '1,80p'")
    (tmp_path / "runtime.log").write_text("[INFO] Core ... SUCCESS [  1.421 s]\n"
                                         "[INFO] Extra ... FAILURE [01:06 min]\n"
                                         "threshold [  1.421 s]\n")
    assert run(command, tmp_path).stdout.splitlines() == [
        "[INFO] Core ... SUCCESS [<duration>]", "[INFO] Extra ... FAILURE [<duration>]",
        "threshold [  1.421 s]"]
    with pytest.raises(ValueError):
        maven(33, "cat unrelated.log")


def test_pdf_drain_keeps_pipefail_and_control_flow(tmp_path):
    result = run(pdf(19, "seq 100000 | sort -n | head -2 && echo listed"), tmp_path)
    assert result.returncode == 0 and result.stdout == "1\n2\nlisted\n"
    assert run(pdf(19, "false | head -20 && echo listed"), tmp_path).returncode == 1
    result = run(pdf(17, "seq 100000 | head -5 && echo unreachable"), tmp_path)
    assert result.returncode == 0 and result.stdout == "1\n2\n3\n4\n5\n"
    assert pdf(19, "head -80 input") == "head -80 input"


@pytest.mark.parametrize(("index", "line", "expected"), [
    (23, "npm error A complete log of this run can be found in: /logs/2025-04-20T11_22_33_444Z-debug-4.log",
     "npm error A complete log of this run can be found in: /logs/<time>-debug-4.log"),
    (25, "added 123 packages in 17s", "added 123 packages in <duration>"),
])
def test_pdf_npm_retains_errors_counts_and_exit(index, line, expected, tmp_path):
    (tmp_path / "log").write_text(line + "\nnpm error Other 22s\n")
    command = pdf(index, "false; status=$?; cat log | head -40; exit $status")
    result = run(command, tmp_path)
    assert result.stdout.splitlines() == [expected, "npm error Other 22s"]
    assert result.returncode == 1


def test_pdf_pins_jasmine_and_keeps_result_text(tmp_path):
    command = pdf(42, "node_modules/.bin/jasmine --filter=abc; tail -25 /tmp/log; exit 0")
    assert "--seed=13743 --filter=abc" in command
    assert "--random=false" in pdf(69, "node_modules/.bin/jasmine run")
    (tmp_path / "log").write_text("30 specs, 1 failure\nFinished in 8.341 seconds\n")
    result = run(pdf(72, "grep -E 'specs|Finished in ' log | head -40"), tmp_path)
    assert result.stdout.splitlines() == ["30 specs, 1 failure", "Finished in <duration>"]


def test_pdf_gulp_and_unified_diff(tmp_path):
    command = pdf(38, "tail -20 /tmp/log; exit 0")
    (tmp_path / "log").write_text("[11:22:33] Finished 'step' after 3.12 s\n"
                                  "[11:22:33] Error 21 ms\n")
    out = run(command.replace("/tmp/log", "log"), tmp_path)
    assert out.stdout.splitlines() == ["[time] Finished 'step' after <duration>", "[time] Error 21 ms"]
    command = pdf(64, "diff -u /tmp/a /tmp/b || true; node_modules/.bin/jasmine run; tail -5 /tmp/log; exit 0")
    assert "--label=/tmp/a --label=/tmp/b /tmp/a /tmp/b" in command
    assert "--seed=67085 run" in command


@pytest.mark.skipif(not shutil.which("node"), reason="offline font expression needs Node.js")
def test_pdf_font_boundaries():
    # No dependency tree required. Match PDF.js Dict.getKeys returning a Map iterator.
    script = """
const assert = require("node:assert/strict");
const Font = class {}, file = null, newProperties = {};
function font(baseFontName, extra = [], type = "Type1", cssFontInfo = null) {
  const dict = new Map(["Type", "Subtype", "BaseFont", ...extra].map(k => [k, true]));
  dict.getKeys = () => dict.keys();
  const standardFontName = ["Helvetica", "Courier"].includes(baseFontName) ? baseFontName : null;
""" + stabilize._FACE + """
}
function split(a, b, id = "f2") {
  const currentTextState = { font: a, loadedName: "f1" };
  const textState = { font: b, loadedName: id };
  return """ + stabilize._DIFFERENT + """;
}
const regular = font("Helvetica");
assert.equal(split(regular, font("Helvetica")), false);
assert.equal(split(regular, font("Courier")), true);
for (const key of ["Encoding", "ToUnicode", "Widths", "FontDescriptor", "FontMatrix"]) {
  assert.equal(split(regular, font("Helvetica", [key])), true);
}
assert.equal(split(regular, font("Helvetica", [], "Type3")), true);
assert.equal(split(regular, font("Helvetica", [], "Type1", {})), true);
assert.equal(split(font("Custom"), font("Custom")), true);
assert.equal(split(font("Custom"), font("Custom"), "f1"), false);
"""
    subprocess.run(["node", "-"], input=script, text=True, check=True)


def test_pdf_negative_control_restores_original_source(tmp_path):
    # Exercise the injected Python against a tiny synthetic donor and API case.
    path = tmp_path / "core.js"
    api = tmp_path / "test/unit/api_spec.js"
    api.parent.mkdir(parents=True)
    api.write_text('buildGetDocumentParams("issue14755.pdf")\nexpect(items).toEqual([\n'
                   + "jasmine.objectContaining({}),\n" * 3 + "]);\n    });\nnextCase();")
    original = stabilize._RETURN + "\ncompareOldNames"
    path.write_text(original)
    for index, before, after in [(63, "compareOldNames", stabilize._CHANGE),
                                  (74, stabilize._CHANGE, "compareOldNames")]:
        fixture = ("from pathlib import Path\np = Path('core.js')\ns = p.read_text()\n"
                   f"old = {before!r}\nnew = {after!r}\n"
                   "p.write_text(s.replace(old, new, 1))")
        code = stabilize._font_edit(index, fixture)
        subprocess.run([sys.executable, "-IB", "-c", code], cwd=tmp_path, check=True)
        if index == 63:
            assert path.read_text() == stabilize._FACE + "\n" + stabilize._DIFFERENT
            assert "fragments.map" in api.read_text() and "nextCase();" in api.read_text()
    assert path.read_text() == original


def test_pdf_reached_eval_uses_observed_seed_and_only_filters_the_loopback_banner(tmp_path):
    source = "npx jasmine --filter=abc; tail -40 /tmp/jasmine-eval.log; exit 0"
    command = stabilize.cli_edit(39, source)
    assert "--seed=53353 --filter=abc" in command and "--seed=" not in pdf(39, source)
    (tmp_path / "log").write_text("Server running at http://127.0.0.1:39309/\n"
                                  "unexpected http://127.0.0.1:39309/\n"
                                  "20 specs, 0 failures\nFinished in 1.234 seconds\n")
    output = run(command.split("; ", 1)[1].replace("/tmp/jasmine-eval.log", "log"), tmp_path)
    assert output.stdout.splitlines() == ["Server running at http://127.0.0.1:<port>/",
                                          "unexpected http://127.0.0.1:39309/",
                                          "20 specs, 0 failures", "Finished in <duration>"]


def test_formatter_reader_keeps_path_and_unchanged_flag(monkeypatch):
    from evaluation.workloads.common.replay.replay import compare_operation, operation_reader
    from evaluation.workloads.runner.events import identity
    from evaluation.workloads.tasks.pdf import formatter, loopback

    g = dict(task="pdf", digest=loopback.GRAPH, digests_only=True)
    line = "test/unit/evaluator_spec.js 203ms (unchanged)\n"
    view = dict(stdout=line, stderr="", stdout_truncated=False, stderr_truncated=False,
                exit_code=0, timed_out=False)
    op = dict(kind="TOOL", command="prettier --write", expected=identity(view), status=0)
    monkeypatch.setitem(formatter.RECORDS, identity(op["command"]), (op["expected"], 203))
    actual = dict(view, stdout=line.replace("203", "188"))
    reader = operation_reader(g, op)
    assert operation_reader(dict(g, digest="0"*64), op) is None
    assert operation_reader(g, dict(op, command="other")) is None
    assert compare_operation(g, op, actual)[2]
    assert compare_operation(g, op, actual, reader=reader) == (identity(actual), identity(view), None)
    for delta in (dict(stdout=line.replace(" (unchanged)", "")), dict(stdout=line.replace("js", "ts")),
                  dict(stdout=line * 2), dict(exit_code=1), dict(stderr="error"), dict(stdout_truncated=True)):
        assert compare_operation(g, op, {**actual, **delta}, reader=reader)[2]


def test_browserslist_age_requires_registered_upstream_and_exact_warning(tmp_path, monkeypatch):
    import json
    from evaluation.workloads.common.replay.asi import folder
    from evaluation.workloads.common.replay.replay import compare_operation, operation_reader
    from evaluation.workloads.runner.events import identity
    from evaluation.workloads.tasks.pdf import browserslist, loopback

    graph = dict(task="pdf", digest=loopback.GRAPH, digests_only=True)
    line = browserslist.WARNING.format(9)
    old = dict(stdout="before\n" + line + "\nafter", stderr="", stdout_truncated=False,
               stderr_truncated=False, exit_code=0, timed_out=False)
    op = dict(kind="TOOL", command="gulp", expected=identity(old), status=0)
    monkeypatch.setitem(browserslist.LINES, identity(op), 1)
    actual = dict(old, stdout=old["stdout"].replace(line, browserslist.WARNING.format(10)))
    cell = folder(tmp_path, "pdf-rollout-bpo", "A")
    assert operation_reader(graph, op, folder=cell) is None
    (tmp_path / "budget-source.json").touch()
    registration = dict(digest=graph["digest"], cap_gib=32, order="A")
    lock = tmp_path / "asi.json"
    lock.write_text(json.dumps(registration))
    assert operation_reader(graph, op, folder=cell) is None
    assert compare_operation(graph, op, actual, reader=browserslist.READER, folder=cell)[2]
    lock.write_text(json.dumps(dict(registration, browserslist=browserslist.POLICY)))
    reader = operation_reader(graph, op, folder=cell)
    assert reader == browserslist.READER
    assert operation_reader(graph, dict(op, command="other"), folder=cell) is None
    assert operation_reader(graph, op, folder=folder(tmp_path, "pdf-rollout-bpo", "I")) is None
    assert compare_operation(graph, op, actual, reader=reader, folder=cell) == (identity(actual), identity(old), None)
    for delta in (dict(stdout=actual["stdout"].replace("10", "11")), dict(stdout=actual["stdout"] + "extra"),
                  dict(exit_code=1), dict(stderr="warning"), dict(stdout_truncated=True)):
        assert compare_operation(graph, op, dict(actual, **delta), reader=reader, folder=cell)[2]

    (tmp_path / "budget-source.json").unlink()
    lock.write_text(json.dumps(dict(task="pdf", digest=graph["digest"], order="SIA", caps_gib=browserslist.ASI_CAPS,
                                    browserslist=browserslist.POLICY)))
    for variant in "ASI":
        cell = folder(tmp_path, "pdf-rollout-bpo", variant)
        assert operation_reader(graph, op, folder=cell) == browserslist.READER
        assert operation_reader(graph, dict(op, command="other"), folder=cell) is None

    from datetime import datetime
    class February(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2027, 2, 15, tzinfo=tz)

    monkeypatch.setattr(browserslist, "datetime", February)
    feb = dict(actual, stdout=actual["stdout"].replace("10", "11"))
    assert compare_operation(graph, op, feb, reader=reader, folder=cell)[2]
    lock.write_text(json.dumps(dict(json.loads(lock.read_text()), browserslist=browserslist.registration())))
    assert compare_operation(graph, op, feb, reader=reader, folder=cell) == (identity(feb), identity(old), None)
    for value in ("12", "011", "11 days"):
        changed = dict(actual, stdout=actual["stdout"].replace("10", value))
        assert compare_operation(graph, op, changed, reader=reader, folder=cell)[2]


def test_pending_reader_requires_every_name_number_and_summary(monkeypatch):
    from evaluation.workloads.common.replay.replay import compare_operation, operation_reader
    from evaluation.workloads.runner.events import identity
    from evaluation.workloads.tasks.pdf import loopback, pending

    def listing(names):
        return ("fixed\n" + "".join(f"{i}) test {n:02d}\n" for i, n in enumerate(names, 1))
                + "1130 specs, 0 failures, 56 pending specs\n")

    g = dict(task="pdf", digest=loopback.GRAPH, digests_only=True)
    order = list(reversed(range(56)))
    view = dict(stdout=listing(order), stderr="", stdout_truncated=False, stderr_truncated=False,
                exit_code=0, timed_out=False)
    op = dict(kind="TOOL", command="gulp", expected=identity(view), status=0)
    monkeypatch.setitem(pending.RECORDS, identity(op["command"]), (op["expected"], 1, bytes(order).hex()))
    reader = operation_reader(g, op)
    text = listing(range(56))
    actual = dict(view, stdout=text)
    assert compare_operation(g, op, actual)[2]
    assert compare_operation(g, op, actual, reader=reader) == (identity(actual), identity(view), None)
    for bad in (text.replace("test 00", "test 01"), text.replace("fixed", "extra"), text.replace("56)", "55)"),
                text.replace("0 failures", "1 failure"), text.replace("1130", "1131"), listing(range(55))):
        assert compare_operation(g, op, dict(actual, stdout=bad), reader=reader)[2]
