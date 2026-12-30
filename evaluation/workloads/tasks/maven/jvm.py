"""A separate replay reader for JVM object diagnostics in the three Maven graphs."""
import json
from pathlib import Path
import re

from evaluation.workloads.common.sampling.flash import MAVEN_SCHEDULE
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.common.replay.replay import _JAVA_ID, _STATUS_CLOCK, MAVEN_UNITS

VERSION = "maven-jvm-references-v4"
_PAIR = re.compile(r"(?m)^ctx=(\d{1,10})\nlmctx=(\d{1,10})\nsame=(true|false)$")
_FACTORY = re.compile(r"(?m)^(?:providerFactory|managerFactory)=org\.apache\.logging\.log4j"
                      r"\.simple\.SimpleLoggerContextFactory@([a-f0-9]{1,8})$")
_CONTEXT = re.compile(r"(?m)^(?:context(?: config)?|(?:BEFORE )?CTX(?: config)?|LOGCTX)="
                      r"org\.apache\.logging\.log4j\.core\.[^\n]+$")
_NAME = re.compile(r"(?:LoggerContext|context)\[name=([0-9a-f]{6,8})[,\]]")
_SEARCH = re.compile(r" main TRACE Trying to find \[log4j2-test([0-9a-f]{6,8})"
                     r"\.(?:properties|ya?ml|js(?:on|n)|xml)\] using ")
_PRINTED_LOGGER = re.compile(r"(?m)^logger=\w+:[A-Z]+ in ([0-9a-f]{6,8})"
                             r" class=class org\.apache\.logging\.log4j\.core\.Logger$")
_SIZE = re.compile(r"\Aexit=0 stdout=([1-9][0-9]*) stderr=0\n")
_TAIL = "\n--- last 30 lines ---\n"


def _counted_tail(cmd, text):
    if ("wc -c < smoke-work/debug-right.out" in cmd and "tail -30 smoke-work/debug-right.out" in cmd
            and _SIZE.match(text) and text.count(_TAIL) == 1):
        return text.index(_TAIL) + len(_TAIL)
    return None


def _slots(op, view):
    """Only instrumented JVM diagnostics. Do not generalize to numbers in application output."""
    cmd = op["command"]
    if op["kind"] != "TOOL" or view["stdout_truncated"] or "stdout_sha256" in view:
        return []
    text = view["stdout"]
    slots = []
    if all(k in cmd for k in ("System.identityHashCode(ctx)", "System.identityHashCode(lmctx)", "ctx == lmctx")):
        for m in _PAIR.finditer(text):
            check(all(0 <= int(m[i]) <= 2147483647 for i in (1, 2)), "invalid JVM hash")
            slots.extend(m.span(i) for i in (1, 2))
    if 'println("providerFactory=' in cmd and 'println("managerFactory=' in cmd:
        slots.extend(m.span(1) for m in _FACTORY.finditer(text))
    context = _CONTEXT.search(text) and ('println("context=' in cmd or 'println("LOGCTX=' in cmd)
    if context:
        # Retain aliasing across all the printed context and configuration fields.
        for line in _CONTEXT.finditer(text):
            slots.extend(m.span("id") for m in _JAVA_ID.finditer(text, line.start(), line.end()))
    # Log4j also renders the class loader's hex identity as the context
    # name. Include both slots in the bijection whenever both are visible.
    logs = text.replace("|", "\n")
    names, loaders, searches = [], [], []
    tail = _counted_tail(cmd, text)
    for m in _STATUS_CLOCK.finditer(logs):
        start = m.end()
        end = logs.find("\n", start)
        end = len(logs) if end == -1 else end
        line = logs[start:end]
        if " DEBUG " not in line and " TRACE " not in line:
            continue
        if "org.apache.logging.log4j.core.LoggerContext@" in line:
            names.extend(v.span(1) for v in _NAME.finditer(logs, start, end))
        search = _SEARCH.match(logs, start, end)
        if search:
            searches.append(search.span(1))
        for v in _JAVA_ID.finditer(logs, start, end):
            if tail is not None:
                slots.append(v.span("id"))
            elif v["owner"].endswith("$AppClassLoader"):
                loaders.append(v.span("id"))
    if names:
        slots.extend(names + loaders)
        # An application may use arbitrary resource names. Only accept the
        # exact name echoed as both a context name and a loader in this log.
        bound = {logs[i:j] for i, j in names} & {logs[i:j] for i, j in loaders}
        if 'println("logger=" + logger + " class=" + logger.getClass())' in cmd:
            searches.extend(m.span(1) for m in _PRINTED_LOGGER.finditer(text))
        slots.extend((i, j) for i, j in searches if logs[i:j] in bound)
    return sorted(slots)


def _signature(values):
    names = {}
    return [names.setdefault(value, len(names)) for value in values]


def restore(op, view, values):
    """Map names back bijectively. The registered digest checks every other byte."""
    text = view["stdout"]
    spans = _slots(op, view)
    actual = [text[a:b] for a, b in spans]
    check(actual and _signature(actual) == _signature(values), "different JVM alias relation")
    tail = _counted_tail(op["command"], text)
    if tail is not None:
        # Only account for visible names in the non-overlapping tail, never
        # count the numbered grep excerpt a second time. All other bytes
        # (including unobserved lines) must have the exact same total size.
        delta = sum(len(value) - (b - a) for (a, b), value in zip(spans, values, strict=True) if a >= tail)
    for (a, b), value in reversed(list(zip(spans, values, strict=True))):
        check(re.fullmatch("[a-f0-9]{1,10}", value), "invalid reference name")
        text = text[:a] + value + text[b:]
    if tail is not None:
        size = _SIZE.match(text)
        text = text[:size.start(1)] + str(int(size[1]) + delta) + text[size.end(1):]
    return dict(view, stdout=text)


def _policy():
    return dict(reader=VERSION, units=MAVEN_UNITS, patterns=identity(
        [(r.pattern, int(r.flags)) for r in (_PAIR, _FACTORY, _CONTEXT, _JAVA_ID, _NAME, _SEARCH,
                                             _PRINTED_LOGGER, _STATUS_CLOCK, _SIZE)]))


def load(base, source):
    path = base / "audit/jvm.json"
    if not path.exists():
        return None
    data = json.loads(path.read_bytes())
    check(source.get("schedule") == MAVEN_SCHEDULE and data["policy"] == _policy()
          and source["digest"] in data["graphs"] and path.read_bytes() == canonical(data) + b"\n",
          "different JVM reader or graph")
    reader = dict(digest=identity(data), references=data["graphs"][source["digest"]])
    if source["strategy"] == "rollout-patr":
        from evaluation.workloads.tasks.maven.space import attach
        attach(reader, source, path.with_name("space.json"))
    return reader


def compile_reader(base):
    from evaluation.workloads.common.graphs.rollout_inventory import approved
    from evaluation.workloads.runner.run import read_graph, read_trajectory
    from evaluation.workloads.runner.engine import validate
    from evaluation.workloads.tasks.maven.maven_prefix import original

    target = base / "controlled"
    graphs = {}
    for p in approved(target, scope="maven"):
        graph = read_graph(p)
        refs = graphs[graph["digest"]] = {}
        if "control" in graph:
            trace = json.loads((base / "prefix-check/check/trajectory.json").read_bytes())
            validate(trace)
            check(trace["reference"] == original(graph) and trace["digest"] == graph["control"]["trace_digest"],
                  "different controlled sample")
        else:
            trace = read_trajectory(base / "upstream/sample" / p.stem / "trajectory.json")
            check(trace["digest"] == graph["sample_digest"], "wrong original sample")
        views = {op["expected"]: op["feedback"] for w in trace["waves"] for q in w["paths"]
                 for op in q["ops"] if op["kind"] == "TOOL"}
        for wave in graph["waves"]:
            for q in wave["paths"]:
                for op in q["ops"]:
                    if op["kind"] != "TOOL":
                        continue
                    key = op["expected"]
                    view = views[key]
                    check(identity(view) == key, "changed original tool capture")
                    spans = _slots(op, view)
                    if spans:
                        ids = refs[key] = [view["stdout"][a:b] for a, b in spans]
                        check(restore(op, view, ids) == view, "irreversible JVM mapping")
        if graph["strategy"] == "rollout-patr":
            from evaluation.workloads.tasks.maven.space import compile_space
            compile_space(target / "audit/space.json", graph, views)
    dest = target / "audit/jvm.json"
    payload = canonical(dict(policy=_policy(), graphs=graphs)) + b"\n"
    if dest.exists():
        check(dest.read_bytes() == payload, "different replay reader")
    else:
        with dest.open("xb") as f:
            f.write(payload)
    print(VERSION, [len(g) for g in graphs.values()])


if __name__ == "__main__":
    import os
    import sys
    from evaluation.workloads.runner.run import API_KEYS
    check(not any(os.getenv(k) for k in API_KEYS), "remove model credentials before offline compilation")
    os.umask(0o077)
    compile_reader(Path(sys.argv[1]).resolve(strict=True))
