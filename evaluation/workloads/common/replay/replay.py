"""Versioned feedback comparisons. Raw responses always identify prefixes."""
import ast
from hashlib import sha256
import re

from evaluation.workloads.common.sampling import derived, flash
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.engine import LIMIT
from evaluation.workloads.tasks.c4 import space as c4_space
from evaluation.workloads.tasks.cython import functions
from evaluation.workloads.tasks.fasttext import log_sizes, training
from evaluation.workloads.tasks.maven import stabilize
from evaluation.workloads.tasks.pdf import browserslist, formatter, pending
from evaluation.workloads.tasks.pdf import display as pdf_display

_DURATION = re.compile(
    r"(?m)^(\[INFO\] [^\n]+ \.{2,} (?:FAILURE|SUCCESS) \[) *[0-9]+\.[0-9]{3} s\]$"
)
_TOTAL = re.compile(r"(?m)^(\[INFO\] Total time: ) +[0-9]+\.[0-9]{3} s$")
_FINISHED = re.compile(r"(?m)^(\[INFO\] Finished at: )\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
_NUMBERED_INFO = re.compile(r"(?m)^([1-9][0-9]*[:-])(\[INFO\] [^\n]+)$")
_PIPE_LOG = re.compile(
    r"(?m)^((?:[\w.-]+ )?exit=\d{1,3} stdout=)([^\n]*\|)( stderr=)$"
)
_STREAM_LABEL = re.compile(r"(?m)^((?:INFO_|DEBUG_)?std(?:out|err)=)([^\n]+)$")
MAVEN_UNITS = "maven-runtime-units-v1"
_MINUTES = re.compile(
    r"(?m)^((?:[1-9][0-9]*[:-])?\[INFO\] (?:Total time: +|[^\n]+ \.{2,} "
    r"(?:FAILURE|SUCCESS) \[ *))([0-9]{2}):([0-5][0-9]) min(\]?)$"
)


_CLOCK = re.compile(r"(?m)^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3,9}Z"
                    r"(?= main ERROR Log4j API could not find a logging provider\.$)")


def provider_clock(view):
    """Preserve the failed experiment, including the exact provider error."""
    if view["stdout_truncated"]:
        return view
    text = view["stdout"]
    match = _CLOCK.search(text)
    if match:
        # One developer also ran wc on that single-line diagnostic.
        length = len(text[match.start():].split("\n", 1)[0].encode()) + 1
        prefix = f"result 0\n{length} smoke.out\n 0 smoke.err\n{length} total\n"
        if text[:match.start()] == prefix:
            text = prefix.replace(str(length), "<length>") + text[match.start():]
        text = _CLOCK.sub("<timestamp>", text)
    return dict(view, stdout=text)


def runtime_units(graph, op, view):
    """Convert Maven mm:ss min to the registered seconds syntax, before comparison.

    Retain the entire message and only use the existing summary parser. No
    conversion at compilation, on a literal output or outside the matching rule.
    """
    source = graph.get("source", graph)
    if not flash.maven_graph(source) or op["kind"] != "TOOL":
        return view
    def seconds(m):
        if m[1].rstrip().endswith("[") != bool(m[4]) or not int(m[2]):
            return m[0]
        return m[1] + str(int(m[2]) * 60 + int(m[3])) + ".000 s" + m[4]
    out = view.copy()
    for stream in ("stdout", "stderr"):
        if (stream + "/maven-summary" in op.get("replay_rules", [])
                and not view[stream + "_truncated"] and stream + "_sha256" not in view):
            out[stream] = _MINUTES.sub(seconds, view[stream])
    return out
# Only for the registered one-fork check. Preserve sizes, names, modes, log
# levels, failure text and line order. Never strip timestamps from data values.
_LIST_DATE = re.compile(
    r"(?m)^([dl-][rwxstST-]{9}\s+\d+ +\S+ +\S+ +\d+ +)"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) +\d{1,2} +\d\d:\d\d(?= )"
)
_LOG_TIME = re.compile(
    r"(?m)^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d{3,9})?Z?"
    r"(?= (?:main |StatusLogger )?(?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL) )"
)

# Explicit, offline-only extension for Log4j StatusLogger diagnostics. The
# original comparison remains reproducible without this profile. Keep grep
# line numbers, worker IDs, plugin count, loader identity and severity exact.
LOG4J_CLOCKS = "log4j-clocks-v1"
UNUSED_VARIABLES = "maven-diagnostics-v1"
MAVEN_DIAGNOSTICS = "maven-diagnostics-v2"
PROFILES = (LOG4J_CLOCKS, UNUSED_VARIABLES, MAVEN_DIAGNOSTICS)
_STATUS_CLOCK = re.compile(
    r"(?m)^((?:[0-9]+:)?)\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[.]\d{3,9}Z"
    r"(?= (?:main|pool-\d+-thread-\d+) (?:TRACE|DEBUG|INFO|WARN|ERROR|FATAL) )"
)
_PLUGIN_TIME = re.compile(
    r"(?m)^((?:[0-9]+:)?<timestamp> main DEBUG Took )\d+[.]\d{6}"
    r"(?= seconds to load \d+ plugins from jdk\.internal\.loader\.ClassLoaders\$AppClassLoader@[0-9a-f]+$)"
)


_WARNING = re.compile(
    r"^([0-9]+:)(\[WARNING\] /[^\n]+?\.java:)\[\d+,\d+\] \[([A-Za-z][A-Za-z0-9]*)\] [^\n]+\n$"
)


def _compiler_warnings(value, truncated, profile, *, groups=None):
    """Keep grep offsets fixed. Only sort adjacent complete warnings from one file."""
    if truncated:
        # Guest capture concatenates equal head and tail buffers. Never parse
        # the seam or reorder a partial group. Leave the entire tail alone.
        raw = value.encode()
        if len(raw) != 24576 or "\ufffd" in value:
            return value
        end = raw.rfind(b"\n", 0, len(raw) // 2)
        if end < 0:
            return value
        end = len(raw[:end + 1].decode())
    else:
        end = len(value)
    lines = value[:end].splitlines(keepends=True)
    index = 0
    while index < len(lines):
        first = _WARNING.fullmatch(lines[index])
        if first is None or (profile == UNUSED_VARIABLES and first[3] != "UnusedVariable"):
            index += 1
            continue
        start, offsets, warnings = index, [], []
        while index < len(lines):
            match = _WARNING.fullmatch(lines[index])
            if not match or (match[2], match[3]) != (first[2], first[3]):
                break
            offsets.append(match[1])
            warnings.append(lines[index][len(match[1]):])
            index += 1
        if not truncated or index < len(lines):
            if groups is not None and len(warnings) > 1:
                groups.append(len(warnings))
            lines[start:index] = [p + w for p, w in zip(offsets, sorted(warnings), strict=True)]
    return "".join(lines) + value[end:]


def replay_feedback(task, view, *, scope=None, profile=None):
    if profile is not None and (profile not in PROFILES or scope != "maven-fork" or task != "maven"):
        raise ValueError("unknown clock comparison")
    if task != "maven":
        return view
    view = provider_clock(view)
    out = view.copy()
    for stream in ("stdout", "stderr"):
        value = view[stream]
        if not view[stream + "_truncated"]:
            value = _DURATION.sub(r"\1<duration>]", value)
            value = _TOTAL.sub(r"\1<duration>", value)
            value = _FINISHED.sub(r"\1<timestamp>", value)
            if scope == "maven-fork":
                value = _LIST_DATE.sub(r"\1<date>", value)
                value = _LOG_TIME.sub("<timestamp>", value)
                if profile in PROFILES:
                    value = _STATUS_CLOCK.sub(r"\1<timestamp>", value)
                    value = _PLUGIN_TIME.sub(r"\1<duration>", value)
        if profile in (UNUSED_VARIABLES, MAVEN_DIAGNOSTICS) and stream == "stdout":
            value = _compiler_warnings(value, view[stream + "_truncated"], profile)
        out[stream] = value
    return out


# Only complete, recognized diagnostics may differ. The historical code above
# remains the exact decoder for the original Maven engineering batches.
_TEST_DURATION = re.compile(
    r"(?m)^(Ran \d+ tests? in )\d+\.\d+(s)$|"
    r"^((?:=+ )?\d+ (?:passed|failed|errors?|skipped|warnings?|xfailed|xpassed)"
    r"(?:, \d+ (?:passed|failed|errors?|skipped|warnings?|xfailed|xpassed))* in )\d+\.\d+(s(?: =+)?)$"
)
# Pytest -k and -m include deselected counts. Keep the counts and all outcomes.
_PYTEST_DURATION = re.compile(_TEST_DURATION.pattern.replace("passed|failed|", "passed|failed|deselected|"))
_SHELL_TIME = re.compile(
    r"(?m)^real\t\d+m\d+\.\d{3}s\nuser\t\d+m\d+\.\d{3}s\nsys\t\d+m\d+\.\d{3}s$"
)
_PYTEST_INSTANCE = re.compile(r"(?m)^(?P<owner>self = <[\w.]+\.Test\w* object at )(?P<id>0x[0-9a-f]{6,16})(?=>$)")
_LOGGER = re.compile(r"(?m)^(?:\d+:)?<timestamp> (?:main|pool-\d+-thread-\d+) (?:DEBUG|TRACE) [^\n]+$")
_JAVA_ID = re.compile(
    r"(?P<owner>jdk\.internal\.loader\.ClassLoaders\$AppClassLoader|"
    r"org\.apache\.logging\.log4j\.core\.(?:LoggerContext|config\.(?:builder\.impl\.BuiltConfiguration|"
    r"DefaultConfiguration|ConfigurationFactory\$Factory)))@(?P<id>[a-f0-9]{1,8})\b"
)
_COMMON = ("listing-date", "test-duration", "shell-time", "pytest-instance")
_JAVA = ("maven-summary", "log4j-time", "log4j-instance", "compiler-order")

# A separate engineering comparison. Neither backend's service file is
# accepted on the other backend. Match only an actual guest root inventory.
GUEST_FILES = "guest-files-v1"
GUEST_RULE = "stdout/guest-files"
TOOL_DIAGNOSTICS = "tool-diagnostics-v2"
RATE_RULE = "stdout/codec-throughput"
BYTE_RULE = "stdout/verified-listing-date"


def diagnostic_rule(profile, rules):
    return (profile in (GUEST_FILES, TOOL_DIAGNOSTICS) and rules == [GUEST_RULE]
            or profile == TOOL_DIAGNOSTICS and rules in ([RATE_RULE], [BYTE_RULE]))


def shell_limit(op):
    """Recover a paired Linux process/signal limit from a real Bash inventory."""
    v = op["feedback"]
    if (v["exit_code"] or v["stdout_truncated"] or "stdout_sha256" in v
            or not re.search(r"(?:^|[;\n]) *ulimit -a *$", op["command"])):
        return None
    sig = re.findall(r"(?m)^pending signals +\(-i\) ([1-9]\d*)$", v["stdout"])
    proc = re.findall(r"(?m)^max user processes +\(-u\) ([1-9]\d*)$", v["stdout"])
    return int(proc[0]) if len(proc) == 1 and sig == proc else None


_RATE = re.compile(
    r"(?m)^(level \d+ comp \d+ ratio \d+(?:\.\d+)? speed_MBps )\d+\.\d{1,2}$|"
    r"^((?:zlib|bz2|lzma)-\d+(?:-mem\d+)? +out= *\d+ ratio=\d+\.\d{4} comp_MBps=) *\d+\.\d{2}"
    r"( decomp_MBps=) *\d+\.\d{2}( ok=(?:True|False))$"
)
_BYTE_NAME = re.compile(r"""(?<!\w)b(["'])(?:[a-zA-Z0-9_.-]|\\x[0-9a-fA-F]{2}){1,255}\1""")


def diagnostic(graph, op, view):
    """Two opt-in, independently checkable diagnostics for engineering forks."""
    text = view["stdout"]
    if view["stdout_truncated"] or view["exit_code"]:
        return None, None
    if "stdout_sha256" not in view:
        if "time.monotonic()" not in op["command"] or "\ufffd" in text:
            return None, None
        value, count = _RATE.subn(lambda m: m[1] + "<rate>" if m[1] else
                                  m[2] + "<rate>" + m[3] + "<rate>" + m[4], text)
        if count:
            return dict(view, stdout=value, comparison_rules=[RATE_RULE]), RATE_RULE
    elif "\ufffd" in text and _LIST_DATE.search(text):
        # A listing may mix raw file names and clocks. Use only a unique
        # explicit byte literal already present in the recorded commands.
        # Verify the original stream on both sides *before* comparing dates.
        names = {ast.literal_eval(m[0]) for w in graph["waves"] for p in w["paths"] for o in p["ops"]
                 for m in _BYTE_NAME.finditer(o.get("command", "")) if "\\x" in m[0]}
        basenames = {p.rsplit("/", 1)[-1] for p in re.findall(r"(?m)^f (/[^\n]+) \d+$", text)}
        names = {b for b in names if b"/" not in b and b"\n" not in b and b"\0" not in b
                 and "\ufffd" in b.decode(errors="replace") and b.decode(errors="replace") in basenames}
        if len(names) != 1:
            return None, None
        name, = names
        decoded = name.decode(errors="replace")
        parts = text.split(decoded)
        if any("\ufffd" in part for part in parts):
            return None, None
        data = name.join(part.encode() for part in parts)
        if len(data) != view["stdout_bytes"] or sha256(data).hexdigest() != view["stdout_sha256"]:
            return None, None
        value = _LIST_DATE.sub(r"\1<date>", text)
        normalized = name.join(part.encode() for part in value.split(decoded))
        return dict(view, stdout=value, stdout_bytes=len(normalized),
                    stdout_sha256=sha256(normalized).hexdigest(), comparison_rules=[BYTE_RULE]), BYTE_RULE
    return None, None


def guest_inventory(view, backend, token):
    from evaluation.workloads.runner.backends import STATIC, UPSTREAM
    if view["stdout_truncated"] or "stdout_sha256" in view or view["exit_code"] != 0:
        return None
    service = {UPSTREAM: "f /run/agentenv-runsv.pid\n", STATIC: "f /run/idax-helper.log\n"}
    lines = view["stdout"].splitlines(keepends=True)
    if backend not in service or not re.fullmatch("[a-f0-9]{32}", token):
        return None
    marker = "f /.ablation-cow-" + token + "\n"
    if (not {"d /etc\n", "d /run\n", "d /var\n"} <= set(lines)
            or [s for s in lines if "/.ablation-cow-" in s] != [marker]
            or [s for s in lines if s in service.values()] != [service[backend]]):
        return None
    # Preserve both slots, including order, multiplicity and all adjacent output.
    lines[lines.index(marker)] = "f /.ablation-cow-<verified-root>\n"
    lines[lines.index(service[backend])] = "f /run/<verified-service>\n"
    return dict(view, stdout="".join(lines), comparison_rules=[GUEST_RULE])


def guest_evidence(result, event):
    start, = (e for e in result["events"] if e["kind"] in ("START", "FORK")
              and all(e[k] == event[k] for k in ("group_id", "branch_id", "sandbox_id")))
    root, = (r for r in result["guest_capabilities"] if identity(r) == start["guest_config_id"])
    return result["backend"], root["isolation"]["token"]


def maven_presentation():
    """Bind the log reader at compilation, separately from the sampler's message patterns."""
    return dict(version="maven-log-view-v1", patterns_sha256=identity(
        [(r.pattern, int(r.flags)) for r in (_NUMBERED_INFO, _PIPE_LOG, _STREAM_LABEL)]))


def _summary(text):
    text = _DURATION.sub(r"\1<duration>]", text)
    text = _TOTAL.sub(r"\1<duration>", text)
    return _FINISHED.sub(r"\1<timestamp>", text)


def _log_clock(text):
    value = _STATUS_CLOCK.sub(r"\1<timestamp>", _LOG_TIME.sub("<timestamp>", text))
    return _PLUGIN_TIME.sub(r"\1<duration>", value)


def _log_view(text, transform):
    """Apply the same parser to status output printed with tr '\\n' '|'.

    Re-encode each field in place. Preserve separators, trailing pipes, labels,
    exit status and every other byte. Never split arbitrary pipe-delimited data.
    """
    def parse(match):
        lines = match[2].replace("|", "\n")
        return match[1] + transform(lines).replace("\n", "|") + match[3]
    value = _STREAM_LABEL.sub(lambda m: m[1] + transform(m[2]), transform(text))
    return _PIPE_LOG.sub(parse, value)


def preflight(raw):
    """Locate environment-sensitive observations without changing replay eligibility."""
    source = dict(raw, presentation=maven_presentation()) if flash.maven_graph(raw) else raw
    for wave in raw["waves"]:
        for path in wave["paths"]:
            index = 0
            for op in path["ops"]:
                if op["kind"] == "WAIT":
                    continue
                index += 1
                if op["kind"] != "TOOL":
                    continue
                v = op["feedback"]
                risks = []
                if "/.ablation-cow-" in v["stdout"]:
                    risks.append("guest-inventory")
                if shell_limit(op) is not None:
                    risks.append("guest-limits")
                if "time.monotonic()" in op["command"] and _RATE.search(v["stdout"]):
                    risks.append("codec-throughput")
                for stream in ("stdout", "stderr"):
                    if v[stream + "_truncated"]:
                        risks.append(stream + "/truncated")
                    if "\ufffd" in v[stream]:
                        risks.append(stream + "/binary")
                compared, rules = freeze_comparison(source, path["id"], op)
                if source is not raw and compared != comparison(raw, v)[0]:
                    for name, pattern in (("numbered-info", _NUMBERED_INFO), ("pipe-log", _PIPE_LOG),
                                          ("stream-label", _STREAM_LABEL)):
                        if any(pattern.search(v[k]) for k in ("stdout", "stderr")):
                            risks.append(name)
                if risks or rules:
                    yield dict(branch=path["id"], operation=index, rules=" ".join(rules) or "exact",
                               review=" ".join(risks))


def _capture_bytes(schedule, task):
    check(schedule in (None, flash.MAVEN_SCHEDULE, *flash.FOUR_WAY), "unknown capture schedule")
    check(schedule not in flash.FOUR_WAY or task, "shared capture needs a task")
    return flash.MAVEN_CAPTURE if flash.maven_graph(dict(schedule=schedule, task=task)) else LIMIT


def policy(*, schedule=None, task=None, scope=None):
    """Part of the registration, the trace and the replay input."""
    duration = _PYTEST_DURATION if scope == derived.PYTEST_SCOPE else _TEST_DURATION
    patterns = (_LIST_DATE, duration, _SHELL_TIME, _PYTEST_INSTANCE, _DURATION, _TOTAL,
                _FINISHED, _LOG_TIME, _STATUS_CLOCK, _PLUGIN_TIME, _WARNING, _LOGGER, _JAVA_ID)
    common = list(_COMMON)
    return dict(version="tool-feedback-v1", common=common, maven=list(_JAVA),
                patterns_sha256=identity([(r.pattern, int(r.flags)) for r in patterns]),
                truncated="full-sha256", capture_bytes=_capture_bytes(schedule, task), other="exact")


def check_capture(view, *, schedule=None, task=None):
    limit = _capture_bytes(schedule, task)
    for stream in ("stdout", "stderr"):
        text = view[stream]
        truncated = view[stream + "_truncated"]
        check(type(truncated) is bool and isinstance(text, str), "invalid stream capture")
        if truncated or "\ufffd" in text:
            size = view.get(stream + "_bytes")
            check(re.fullmatch("[0-9a-f]{64}", view.get(stream + "_sha256", ""))
                  and type(size) is int and size > 0 and (size > limit) == truncated,
                  "incomplete full-stream digest")
        else:
            check(stream + "_sha256" not in view and len(text.encode()) <= limit,
                  "unexpected stream digest or length")


def check_rules(task, rules, *, scope=None):
    allowed = _COMMON + (_JAVA if task == "maven" else ())
    permitted = {s + "/" + k for s in ("stdout", "stderr") for k in allowed}
    check(isinstance(rules, list) and rules and all(r in permitted for r in rules)
          and rules == sorted(set(rules)), "invalid feedback rules")


def _instances(text, *, java=False, names=None):
    # Within a single diagnostic retain the class, occurrence order and
    # equality relations between instances. Never scrub error text or UUIDs.
    if names is None:
        names = {}
    def replace(match):
        key = match["owner"], match["id"]
        return match["owner"] + ("@" if java else "") + "<instance-" + str(names.setdefault(key, len(names))) + ">"
    if not java:
        return _PYTEST_INSTANCE.sub(replace, text)
    return _LOGGER.sub(lambda line: _JAVA_ID.sub(replace, line[0]), text)


def comparison(graph, view):
    """Return a side-effect-free view and the exact rules that fired."""
    source = graph.get("source", graph)
    if "protocol" not in source:
        return replay_feedback(source["task"], view, scope=source.get("scope"),
                               profile=source.get("clock_profile")), []
    schedule = source.get("schedule")
    if "presentation" in source:
        check(schedule and source["task"] == "maven" and source["presentation"] == maven_presentation(),
              "different Maven presentation")
    expected = policy(schedule=schedule, task=source["task"], scope=source.get("scope"))
    duration = _PYTEST_DURATION if source.get("scope") == derived.PYTEST_SCOPE else _TEST_DURATION
    check(source["protocol"] == flash.PROTOCOL and source["limits"]["feedback_policy"] == expected,
          "different feedback policy")
    check_capture(view, schedule=schedule, task=source["task"])
    out, applied = view.copy(), []
    for stream in ("stdout", "stderr"):
        if view[stream + "_truncated"] or stream + "_sha256" in view:
            continue
        def apply(name, value):
            if out[stream] != value:
                applied.append(stream + "/" + name)
                out[stream] = value
        apply("listing-date", _LIST_DATE.sub(r"\1<date>", out[stream]))
        apply("test-duration", duration.sub(r"\1\3<duration>\2\4", out[stream]))
        apply("shell-time", _SHELL_TIME.sub("real\t<duration>\nuser\t<duration>\nsys\t<duration>", out[stream]))
        apply("pytest-instance", _instances(out[stream]))
        if source["task"] == "maven":
            value = _summary(out[stream])
            if "presentation" in source:
                # Parse only the message. The exact grep offset, delimiter, number
                # and order of lines all remain part of the comparison digest.
                value = _NUMBERED_INFO.sub(lambda m: m[1] + _summary(m[2]), value)
            apply("maven-summary", value)
            if "presentation" in source:
                aliases = {}
                apply("log4j-time", _log_view(out[stream], _log_clock))
                apply("log4j-instance", _log_view(out[stream], lambda s: _instances(s, java=True, names=aliases)))
            else:
                apply("log4j-time", _log_clock(out[stream]))
                apply("log4j-instance", _instances(out[stream], java=True))
            if stream == "stdout":
                # Even a sorted sample must declare the rule before replay.
                groups = []
                out[stream] = _compiler_warnings(out[stream], False, MAVEN_DIAGNOSTICS, groups=groups)
                if groups:
                    applied.append(stream + "/compiler-order")
    if applied:
        out["comparison_rules"] = sorted(applied)
    return out, sorted(applied)


def reviewed_display(graph, op):
    from evaluation.workloads.tasks.xarray import display
    for reader in (display, stabilize):
        if reader.selected(graph, op):
            return reader


def freeze_comparison(graph, branch, op):
    """An explicitly reviewed side-branch display may have an extra comparison rule."""
    view = op["feedback"]
    reader = reviewed_display(graph, op) if branch.startswith("b") else None
    if reader:
        check_capture(view, schedule=graph.get("schedule"), task=graph.get("task"))
        check(identity(view) == op["expected"], "changed tool proof")
        return reader.project(graph, op, view)
    return comparison(graph, view)


def compare_feedback(graph, view):
    return comparison(graph, view)[0]


def operation_reader(source, op, *, folder=None):
    if source.get("task") == "cython" and source.get("continued_from") == functions.REVISED:
        from evaluation.workloads.tasks.cython import display
        if display.selected(source, op):
            return display.READER
    if c4_space.selected(source, op):
        return c4_space.READER
    if stabilize.verbose(source, op):
        return stabilize.READER
    if flash.maven_graph(source):
        return MAVEN_UNITS
    if functions.applies(source):
        return functions.READER
    if training.selected(source, op):
        return training.READER
    if log_sizes.selected(source, op):
        return log_sizes.READER
    if pdf_display.selected(source, op):
        return pdf_display.READER
    if formatter.selected(source, op):
        return formatter.READER
    if pending.selected(source, op):
        return pending.READER
    if browserslist.selected(source, op, folder):
        return browserslist.READER


def compare_operation(graph, op, view, *, guest=None, reader=None, runtime=None, folder=None):
    """Check a frozen v2 operation. Return both identities even on divergence."""
    if reader is not None and reader != operation_reader(graph.get("source", graph), op, folder=folder):
        return identity(view), None, "capture"
    return _compare(graph, op, view, guest, reader, runtime, folder)


def _compare(graph, op, view, guest, reader, runtime, folder):
    """The caller has selected or validated the reader for this operation."""
    raw = identity(view)
    original = view
    source = graph.get("source", graph)
    schedule = source.get("schedule")
    try:
        if reader and source.get("task") == "cython" and source.get("continued_from") == functions.REVISED:
            from evaluation.workloads.tasks.cython import display
            check_capture(view, schedule=schedule, task=source["task"])
            view = display.restore(op, view, runtime)
        if reader in (formatter.READER, pending.READER, browserslist.READER, log_sizes.READER,
                      training.READER, stabilize.READER, pdf_display.READER):
            check_capture(view, schedule=schedule, task=source.get("task"))
        if reader == stabilize.READER:
            view = stabilize.restore(view)
        if reader == c4_space.READER:
            check_capture(view, schedule=schedule, task=source["task"])
            view = c4_space.restore(view, guest)
        if reader == training.READER:
            view = training.restore(op, view)
        if reader == log_sizes.READER:
            view = log_sizes.restore(view)
        if reader == pdf_display.READER:
            view = pdf_display.restore(op, view)
        if reader == formatter.READER:
            view = formatter.restore(op, view)
        if reader == pending.READER:
            view = pending.restore(op, view)
        if reader == browserslist.READER:
            view = browserslist.restore(op, view, folder)
        if reader == functions.READER:
            check(runtime and runtime["digest"] == functions.DIGEST, "missing function references")
            if op["expected"] in runtime["functions"]:
                view = functions.restore(op, view, runtime["functions"][op["expected"]])
            if source["digest"] == functions.REVISED and op["expected"] == functions.SUMMARY:
                check_capture(view, schedule=schedule, task=source.get("task"))
                view = functions.test_log(op, view)
        elif runtime and "probes" not in runtime:
            check(reader == MAVEN_UNITS and schedule == flash.MAVEN_SCHEDULE, "unexpected JVM sidecar")
            if op["expected"] in runtime.get("available", {}):
                from evaluation.workloads.tasks.maven.space import restore as restore_space
                view = restore_space(op, view, runtime["available"][op["expected"]], guest)
            if op["expected"] in runtime["references"]:
                from evaluation.workloads.tasks.maven.jvm import restore
                view = restore(op, view, runtime["references"][op["expected"]])
        display = reviewed_display(source, op)
        if display and display.RULE in op.get("replay_rules", []):
            check_capture(view, schedule=schedule, task=source.get("task"))
            compared, rules = display.project(source, op, view)
        elif op.get("replay_rules") == [GUEST_RULE]:
            check_capture(view, schedule=schedule, task=source.get("task"))
            if not diagnostic_rule(graph.get("guest_profile"), [GUEST_RULE]) or guest is None:
                return raw, None, "guest_evidence"
            compared = guest_inventory(view, *guest)
            if compared is None:
                return raw, None, "guest_inventory"
            rules = [GUEST_RULE]
        elif diagnostic_rule(graph.get("guest_profile"), op.get("replay_rules")):
            check_capture(view, schedule=schedule, task=source.get("task"))
            compared, rule = diagnostic(graph, op, view)
            if compared is None:
                return raw, None, "diagnostic"
            rules = [rule]
        elif "replay_expected" in op:
            message = runtime_units(graph, op, view) if reader == MAVEN_UNITS else view
            if "clock_proof" in op:
                from evaluation.workloads.tasks.maven.maven_prefix import JAR_RULE, PROFILE, verify_clock
                check(graph.get("source", graph).get("control", {}).get("profile") == PROFILE,
                      "log proof outside controlled tree")
                message = verify_clock(view, op["clock_proof"])
            if "clock_proof" in op and op.get("replay_rules") == [JAR_RULE]:
                check_capture(view, schedule=schedule, task=source.get("task"))
                compared, rules = message, [JAR_RULE]
            else:
                compared, rules = comparison(graph, message)
        else:
            check_capture(view, schedule=schedule, task=source.get("task"))
            compared, rules = view, []
    except (KeyError, TypeError, ValueError):
        return raw, None, "capture"
    actual = raw if compared is original else identity(compared)
    reason = None
    if view["timed_out"] or view["exit_code"] != op["status"]:
        reason = "status"
    elif "c4_scripts" in op and view.get("c4_scripts") != op["c4_scripts"]:
        reason = "script_state"
    elif "c4_frontier" in op and view.get("c4_frontier") != op["c4_frontier"]:
        reason = "c4_frontier"
    elif rules != op.get("replay_rules", []):
        reason = "rules"
    elif actual != op.get("replay_expected", op["expected"]):
        reason = "feedback"
    return raw, actual, reason


def verify_operation(folder, graph, op, view, row, *, guest=None, runtime=None):
    if reader := operation_reader(graph.get("source", graph), op, folder=folder):
        row["reader"] = reader
    if runtime:
        row["reader_digest"] = runtime["digest"]
    raw, actual, reason = _compare(graph, op, view, guest, reader, runtime, folder)
    row.update(raw_feedback_id=raw, feedback_id=actual)
    if reason == "status" and graph.get("task") in ("xarrayclean", "cython", "pdf"):
        from evaluation.workloads.common.replay import pipeline
        alternative = pipeline.matched(graph, op, row, folder=folder)
        if alternative is not op:
            raw, actual, reason = compare_operation(graph, alternative, view, guest=guest,
                                                    reader=row.get("reader"), runtime=runtime)
    if reason is None:
        return
    from evaluation.workloads.runner.events import canonical
    first = dict(graph=graph["digest"], event=row["event_id"], branch=row["branch_id"],
                 operation=row["index"] + 1, kind=op["kind"], reason=reason,
                 raw_expected=op["expected"], raw_actual=raw, rules=op.get("replay_rules", []),
                 expected=op.get("replay_expected", op["expected"]), actual=actual,
                 expected_status=op["status"], actual_status=view["exit_code"])
    try:
        with (folder / "first-divergence.json").open("xb") as out:
            out.write(canonical(first) + b"\n")
    except FileExistsError:
        pass  # A sibling already reported the first mismatch.
    raise ValueError(f"first divergence at {row['branch_id']} {row['event_id']} ({reason})")
